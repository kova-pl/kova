export function layout(module) {
  const bytes = new Uint8Array(WebAssembly.Module.customSections(module, "dylink.0")[0])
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

// The poll slot begins with the continuation pointer. The i64 result, if
// present, is aligned at byte 8 under the wasm32 Keel stackless ABI.
export function bindHost(memory, stack, live, loadChunk, runtime) {
  const pending = new Map(), decoder = new TextDecoder()
  const idAt = address => {
    const bytes = new Uint8Array(memory.buffer)
    address >>>= 0
    const end = bytes.indexOf(0, address)
    if (end === -1) throw Error("invalid chunk ID address")
    return decoder.decode(bytes.subarray(address, end))
  }

  function enter(call) {
    const sp = stack.value
    try { return call() }
    finally { stack.value = sp }
  }

  const host = {
    chunk_ready(address) { return Number(Boolean(live[idAt(address)])) },
    chunk_wait(address, waker, slot) {
      const task = pending.get(slot >>> 0)
      loadChunk(idAt(address)).then(() => enter(() => {
        runtime().keel_wasm_wake(waker)
        runtime().keel_wasm_step()
      }), error => {
        enter(() => runtime().keel_wasm_cancel(waker))
        throw error
      }).catch(error => task?.reject(error))
    },
    call_done(slot) { slot >>>= 0; pending.get(slot).resolve(new DataView(memory.buffer).getBigInt64(slot + 8, true)) },
  }

  return {
    imports(module) {
      const namespaces = {"keel:host": host}
      const lazy = "keel:lazy/"
      for (const {module: provider, name} of WebAssembly.Module.imports(module)) {
        if (!provider.startsWith(lazy)) continue
        const id = provider.slice(lazy.length)
        const symbols = namespaces[provider] ??= Object.create(null)
        symbols[name] = (...args) => live[id][name](...args)
      }
      return namespaces
    },
    async run(id) {
      const entry = await loadChunk(id)
      if (!entry.keel_wasm_start) return enter(entry.keel_fn_main)
      const slot = runtime().keel_wasm_alloc_bytes(16) >>> 0
      if (!slot) throw Error("Wasm call slot allocation failed")
      new Uint8Array(memory.buffer, slot, 16).fill(0)
      try {
        return await new Promise((resolve, reject) => {
          pending.set(slot, {resolve, reject})
          enter(() => entry.keel_wasm_start(slot))
        })
      } finally {
        pending.delete(slot)
        runtime().keel_wasm_free_bytes(slot)
      }
    },
  }
}
