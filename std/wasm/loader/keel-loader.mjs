const wasm = WebAssembly, page = 65536

function layout(module) {
  const bytes = new Uint8Array(wasm.Module.customSections(module, "dylink.0")[0])
  let at = 0
  function uint(end) {
    let value = 0
    for (let shift = 0; shift <= 28 && at < end; shift += 7) {
      const byte = bytes[at++]
      value += (byte & 127) * 2 ** shift
      if (byte < 128 && value <= 0xffffffff) return value
    }
    throw Error("bad dylink.0")
  }
  while (at < bytes.length) {
    const type = bytes[at++], size = uint(bytes.length), end = at + size
    if (end > bytes.length) throw Error("bad dylink.0")
    if (type === 1) return [uint(end), uint(end), uint(end), uint(end)]
    at = end
  }
  return [0, 0, 0, 0]
}

const align = (offset, bits) => Math.ceil(offset / 2 ** bits) * 2 ** bits

export async function createLoader(source, {fetch = globalThis.fetch, baseURL, env = {}} = {}) {
  if (!source.imports) {
    const response = await fetch(source)
    baseURL ??= response.url || source
    source = await response.json()
  }
  const {imports, preload} = source
  const memory = new wasm.Memory({initial: 1}), table = new wasm.Table({element: "anyfunc", initial: 1})
  const stack = new wasm.Global({value: "i32", mutable: true}, page)
  const live = Object.create(null), compiling = new Map()
  let next = page, limit = page, runtime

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
    const ex = new wasm.Instance(module, {...live, env: {...runtime, ...env, memory,
      __indirect_function_table: table, __stack_pointer: stack,
      __memory_base: base, __table_base: slot}}).exports
    ex.__wasm_apply_data_relocs?.()
    ex.__wasm_call_ctors?.()
    live[id] = ex
    if (id.startsWith("keel:keel_rt_core@")) runtime = ex
  }

  async function compile(id) {
    if (!compiling.has(id)) {
      const url = imports[id]
      if (!url) throw Error("unknown chunk " + id)
      compiling.set(id, wasm.compileStreaming(fetch(baseURL ? new URL(url, baseURL) : url)))
    }
    return compiling.get(id).catch(e => { compiling.delete(id); throw e })
  }

  async function loadChunk(id, wakerId) {
    if (!live[id]) {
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
  return {memory, table, loadChunk, ensureLoaded: id => live[id] ?? loadChunk(id)}
}
