import assert from "node:assert/strict"
import {createHash} from "node:crypto"
import {readFile} from "node:fs/promises"
import test from "node:test"
import {gzipSync} from "node:zlib"
import {createLoader} from "../../runtime/wasm/loader/keel-loader.mjs"
import {bindHost} from "../../runtime/wasm/loader/keel-wasm-host.mjs"

const leb = number => {
  const bytes = []
  do {
    const digit = number % 128
    number = Math.floor(number / 128)
    bytes.push(digit | (number ? 128 : 0))
  } while (number)
  return bytes
}
const vector = entries => [...leb(entries.length), ...entries.flat()]
const bytes = contents => [...leb(contents.length), ...contents]
const string = text => bytes([...new TextEncoder().encode(text)])
const section = (kind, payload) => [kind, ...bytes(payload)]

function makeChunk({dependency, seed, memorySize = 4, memoryAlign = 2, tableAlign = 0, runtime = false, useRuntime = false}) {
  const getMemoryBase = [0x23, 0]
  const getTableBase = [0x23, 1]
  const load = [0x28, 2, 0]
  const store = [0x36, 2, 0]
  const functions = [
    ["base", 0, getMemoryBase],
    ["slot", 0, getTableBase],
    ["read", 0, [...getMemoryBase, ...load]],
    ["write", 1, [...getMemoryBase, 0x20, 0, ...store]],
    ["indirect", 0, [...getTableBase, 0x11, 0, 0]],
  ]
  const imports = [
    [...string("env"), ...string("memory"), 2, 0, 1],
    [...string("env"), ...string("__indirect_function_table"), 1, 0x70, 0, 1],
    [...string("env"), ...string("__memory_base"), 3, 0x7f, 0],
    [...string("env"), ...string("__table_base"), 3, 0x7f, 0],
  ]
  if (dependency) {
    imports.push([...string(dependency), ...string("base"), 0, 0])
    functions.push(["readDependency", 0, [0x10, 0, ...load]])
  }
  if (runtime) functions.push(["keel_wasm_wake", 1, functions[3][2]])
  if (useRuntime) {
    imports.push([...string("env"), ...string("read"), 0, 0])
    functions.push(["readRuntime", 0, [0x10, Number(Boolean(dependency))]])
  }

  const firstFunction = Number(Boolean(dependency)) + Number(useRuntime)
  const memoryInfo = [memorySize, memoryAlign, 1, tableAlign].flatMap(leb)
  return Uint8Array.of(
    0, 97, 115, 109, 1, 0, 0, 0,
    ...section(0, [...string("dylink.0"), 2, 1, 0, 1, ...bytes(memoryInfo)]),
    ...section(1, vector([[0x60, 0, 1, 0x7f], [0x60, 1, 0x7f, 0]])),
    ...section(2, vector(imports)),
    ...section(3, vector(functions.map(([, type]) => leb(type)))),
    ...section(7, vector([
      ...functions.map(([name], i) => [...string(name), 0, ...leb(firstFunction + i)]),
      [...string("memory"), 2, 0],
      [...string("table"), 1, 0],
    ])),
    ...section(9, vector([[0, ...getTableBase, 0x0b, 1, ...leb(firstFunction + 2)]])),
    ...section(10, vector(functions.map(([, , code]) => bytes([0, ...code, 0x0b])))),
    ...section(11, vector([[0, ...getMemoryBase, 0x0b, 4, seed, 0, 0, 0]])),
  )
}

function streamingServer(files, importmap) {
  let depth = 0, active = 0, peak = 0
  const requests = [], failOnce = new Set()
  return {
    failOnce,
    reset() { depth = peak = requests.length = 0 },
    metrics() { return {max_waterfall_depth: depth, peak, requests: [...requests]} },
    async fetch(url) {
      const name = new URL(url).pathname.split("/").at(-1)
      if (name === "importmap.json") return Response.json(importmap)
      assert.ok(files[name], `missing fixture for ${name}`)
      requests.push(name)
      if (failOnce.delete(name)) return new Response(null, {status: 503})
      if (active++ === 0) depth++
      peak = Math.max(peak, active)
      const binary = files[name]
      const body = new ReadableStream({
        start(controller) {
          controller.enqueue(binary.subarray(0, 8))
          setTimeout(() => {
            active--
            controller.enqueue(binary.subarray(8))
            controller.close()
          }, 10)
        },
      })
      return new Response(body, {headers: {"Content-Type": "application/wasm"}})
    },
  }
}

test("loader source and gzip fit the byte budgets", async () => {
  const rawSource = await readFile(new URL("../../runtime/wasm/loader/keel-loader.mjs", import.meta.url))
  const source = Buffer.from(rawSource.toString("utf8").replace(/\r\n/g, "\n"))
  const host = await readFile(new URL("../../runtime/wasm/loader/keel-wasm-host.mjs", import.meta.url))
  const gzip = gzipSync(source).length
  const combined = gzip + gzipSync(host).length
  assert.ok(source.length < 3000, `loader source is ${source.length} bytes`)
  assert.ok(gzip < 1500, `loader gzip is ${gzip} bytes`)
  assert.ok(combined < 3000, `loader and host gzip total is ${combined} bytes`)
  console.log(`loader: ${source.length} bytes raw, ${gzip} bytes gzip, ${combined} bytes gzip with host`)
})

test("one streaming batch links a route and three transitive dependencies in shared memory", async () => {
  const rt = "keel:keel_rt_core@00"
  const json = "keel:std.json@01"
  const order = "keel:domain_order@02"
  const ui = "keel:ui_kit@03"
  const route = "keel:editor@04"
  const retry = "keel:retry@05"
  const server = streamingServer({
    "runtime.wasm": makeChunk({runtime: true, seed: 0}),
    "json.wasm": makeChunk({seed: 11, memorySize: 70000, memoryAlign: 17, tableAlign: 2}),
    "order.wasm": makeChunk({dependency: json, seed: 22, memoryAlign: 4}),
    "ui.wasm": makeChunk({dependency: order, seed: 33, tableAlign: 3}),
    "editor.wasm": makeChunk({dependency: ui, seed: 44, memoryAlign: 6}),
    "retry.wasm": makeChunk({seed: 55}),
  }, {
    imports: {
      [rt]: "runtime.wasm", [json]: "json.wasm", [order]: "order.wasm",
      [ui]: "ui.wasm", [route]: "editor.wasm", [retry]: "retry.wasm",
    },
    preload: {
      [json]: [rt], [order]: [rt, json], [ui]: [rt, json, order],
      [route]: [rt, json, order, ui], [retry]: [rt],
    },
  })

  const loader = await createLoader("https://keel.test/assets/importmap.json", {fetch: server.fetch})
  const runtime = await loader.loadChunk(rt)
  const runtimePage = loader.memory.grow(1) * 65536
  new Uint8Array(loader.memory.buffer)[runtimePage] = 77
  server.reset()

  const [editor, overlapping] = await Promise.all([loader.loadChunk(route, 37), loader.ensureLoaded(route)])
  assert.equal(editor, overlapping)
  assert.deepEqual(server.metrics(), {
    max_waterfall_depth: 1, peak: 4, requests: ["json.wasm", "order.wasm", "ui.wasm", "editor.wasm"],
  })

  const jsonExports = loader.ensureLoaded(json)
  const orderExports = loader.ensureLoaded(order)
  const uiExports = loader.ensureLoaded(ui)
  for (const chunk of [runtime, jsonExports, orderExports, uiExports, editor]) {
    assert.equal(chunk.memory, loader.memory)
    assert.equal(chunk.table, loader.table)
  }
  assert.equal(new Uint8Array(loader.memory.buffer)[runtimePage], 77, "loader leaves runtime-grown pages intact")
  assert.equal(jsonExports.base() % 2 ** 17, 0, "memory alignment from dylink.0")
  assert.ok(orderExports.base() >= jsonExports.base() + 70000, "reserves BSS beyond the active data")
  assert.equal(editor.base() % 64, 0)
  assert.equal(jsonExports.slot() % 4, 0)
  assert.equal(uiExports.slot() % 8, 0)
  assert.equal(editor.indirect(), 44, "active element initializes the aligned shared table slot")
  assert.equal(loader.table.get(jsonExports.slot())(), 11)

  assert.equal(editor.readDependency(), 33)
  uiExports.write(99)
  assert.equal(editor.readDependency(), 99, "a WASM store is visible across instances")
  assert.equal(runtime.read(), 37, "successful instantiation calls keel_wasm_wake")

  server.reset()
  assert.equal(loader.ensureLoaded(route), editor, "warm ensureLoaded returns the existing exports synchronously")
  assert.equal(await loader.loadChunk(route, 0), editor)
  assert.equal(runtime.read(), 0, "waker ID zero is valid on a warm load")
  assert.deepEqual(server.metrics(), {max_waterfall_depth: 0, peak: 0, requests: []})

  server.failOnce.add("retry.wasm")
  await assert.rejects(loader.loadChunk(retry, 12))
  assert.equal(runtime.read(), 0, "failed download never wakes the suspended call")
  assert.equal((await loader.loadChunk(retry, 12)).read(), 55)
  assert.deepEqual(server.metrics().requests, ["retry.wasm", "retry.wasm"])
  assert.equal(runtime.read(), 12)
})

test("host rejects unterminated chunk IDs and cancels untracked waits", async () => {
  const memory = new WebAssembly.Memory({initial: 1})
  const bytes = new Uint8Array(memory.buffer)
  const stack = new WebAssembly.Global({value: "i32", mutable: true}, 4096)
  const canceled = []
  const {imports} = bindHost(memory, stack, {route: true}, async () => { throw Error("offline") },
    () => ({keel_wasm_cancel: id => canceled.push(id)}))
  const module = await WebAssembly.compile(makeChunk({seed: 0}))
  const host = imports(module)["keel:host"]
  bytes.set(new TextEncoder().encode("route"), 0)
  bytes[bytes.length - 1] = 65
  assert.equal(host.chunk_ready(0), 1)
  assert.throws(() => host.chunk_ready(bytes.length - 1), /invalid chunk ID address/)
  assert.throws(() => host.chunk_ready(-1), /invalid chunk ID address/)
  host.chunk_wait(0, 29, -1)
  await new Promise(setImmediate)
  assert.deepEqual(canceled, [29])
})

test("poll results are read from the slot before it is freed", async () => {
  const memory = new WebAssembly.Memory({initial: 1})
  const stack = new WebAssembly.Global({value: "i32", mutable: true}, 128)
  const module = await WebAssembly.compile(makeChunk({seed: 0}))
  const slot = 32
  const results = [
    [0, 0, [], undefined],
    [1, 1, [1], true],
    [32, 4, [214, 255, 255, 255], -42],
    [0, 24, Array.from({length: 24}, (_, i) => i + 1), Uint8Array.from({length: 24}, (_, i) => i + 1)],
  ]
  for (const [kind, size, bytes, expected] of results) {
    let host
    const entry = {
      keel_wasm_slot_alloc: () => slot,
      keel_wasm_result_offset: () => 8,
      keel_wasm_result_size: () => size,
      keel_wasm_result_kind: () => kind,
      keel_wasm_start(address) {
        new Uint8Array(memory.buffer, address + 8, size).set(bytes)
        host.call_done(address)
      },
    }
    const freed = []
    const runtime = {keel_wasm_free_bytes(address) {
      freed.push(address)
      new Uint8Array(memory.buffer, address, 8 + size).fill(0)
    }}
    const binding = bindHost(memory, stack, {}, async () => entry, () => runtime)
    host = binding.imports(module)["keel:host"]
    assert.deepEqual(await binding.run("app"), expected)
    assert.deepEqual(freed, [slot])
  }
})

test("external runtime packs share env and fetch verifies SRI", async () => {
  const core = "keel:keel_rt_core@00", task = "keel:keel_rt_task@01", app = "keel:app@02"
  const staticURL = "https://cdn.example/wasm/task.wasm"
  const files = {
    "https://app.example/core.wasm": makeChunk({seed: 1, runtime: true}),
    [staticURL]: makeChunk({seed: 42}),
    "https://app.example/app.wasm": makeChunk({seed: 3, useRuntime: true}),
  }
  const digest = binary => "sha256-" + createHash("sha256").update(binary).digest("base64")
  const map = {
    entry: app,
    imports: {[core]: "core.wasm", [task]: staticURL, [app]: "app.wasm"},
    preload: {[task]: [core], [app]: [core, task]},
    integrity: {[task]: digest(files[staticURL])},
  }
  let corrupt = true
  const loader = await createLoader(map, {
    baseURL: "https://app.example/importmap.json",
    fetch(url, options) {
      const binary = files[url.href]
      assert.ok(binary, url.href)
      assert.equal(options.integrity, url.href === staticURL ? map.integrity[task] : undefined)
      const body = url.href === staticURL && corrupt ? makeChunk({seed: 41}) : binary
      return fetch("data:application/wasm;base64," + Buffer.from(body).toString("base64"), options)
    },
  })
  await assert.rejects(loader.loadChunk(app), /integrity|fetch failed/i)
  corrupt = false
  const entry = await loader.loadChunk(app, 99)
  assert.equal(entry.readRuntime(), 42, "app sees the optional pack's env export")
  assert.equal(loader.ensureLoaded(core).read(), 99, "wake remains bound to core")
})
