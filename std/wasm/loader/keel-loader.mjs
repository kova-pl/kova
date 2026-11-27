import {bindHost, layout} from "./keel-wasm-host.mjs"

const wasm = WebAssembly, page = 65536

const align = (offset, bits) => Math.ceil(offset / 2 ** bits) * 2 ** bits

export async function createLoader(source, {fetch = globalThis.fetch, baseURL, env = {}} = {}) {
  if (!source.imports) {
    const response = await fetch(source)
    baseURL ??= response.url || source
    source = await response.json()
  }
  const {imports, preload, integrity} = source
  const memory = new wasm.Memory({initial: 1}), table = new wasm.Table({element: "anyfunc", initial: 1})
  const stack = new wasm.Global({value: "i32", mutable: true}, page)
  const live = Object.create(null), rtEnv = Object.create(null), compiling = new Map()
  let next = page, limit = page, runtime

  const host = bindHost(memory, stack, live, loadChunk, () => runtime)

  function install(id, module) {
    const [size, ma, slots, ta] = layout(module)
    if (ma > 31 || ta > 31) throw Error("bad dylink.0")
    let base = align(next, ma)
    if (base + size > limit) {
      const end = memory.buffer.byteLength
      base = align(end, ma)
      memory.grow(Math.ceil((base + size - end) / page))
      limit = memory.buffer.byteLength
    }
    next = base + size
    const slot = align(table.length, ta)
    table.grow(slot + slots - table.length)
    const ex = new wasm.Instance(module, {...live, ...host.imports(module), env: {...rtEnv, ...env, memory,
      __indirect_function_table: table, __stack_pointer: stack,
      __memory_base: base, __table_base: slot}}).exports
    ex.__wasm_apply_data_relocs?.()
    ex.__wasm_call_ctors?.()
    live[id] = ex
    if (id.startsWith("keel:keel_rt_")) Object.assign(rtEnv, ex)
    if (id.startsWith("keel:std.")) for (const name in ex)
      if (/^keel_(bytes|collection|typed_buf|cold_err|json)_/.test(name)) rtEnv[name] = ex[name]
    if (id.startsWith("keel:keel_rt_core@")) runtime = ex
  }

  async function compile(id) {
    if (!compiling.has(id)) {
      const url = imports[id]
      if (!url) throw Error("unknown chunk " + id)
      compiling.set(id, wasm.compileStreaming(fetch(baseURL ? new URL(url, baseURL) : url, {integrity: integrity?.[id]})))
    }
    const promise = compiling.get(id)
    return promise.catch(error => {
      if (compiling.get(id) === promise) compiling.delete(id)
      throw error
    })
  }

  async function loadChunk(id, wakerId) {
    if (!live[id]) {
      if (source.prefetch?.[id]) prefetch(id).catch(() => {})
      const batch = [...(preload?.[id] ?? []), id].filter(dep => !live[dep])
      const modules = await Promise.all(batch.map(compile))
      batch.forEach((dep, i) => {
        if (!live[dep]) install(dep, modules[i])
        compiling.delete(dep)
      })
    }
    if (wakerId !== undefined) runtime.keel_wasm_wake(wakerId)
    return live[id]
  }
  const prefetch = phase => Promise.all((source.prefetch?.[phase] ?? []).filter(id => !live[id]).map(compile))
  return {memory, table, loadChunk, prefetch, run: (id = source.entry) => host.run(id),
    ensureLoaded: id => live[id] ?? loadChunk(id)}
}
