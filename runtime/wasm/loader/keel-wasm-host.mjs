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

// Aggregate results are copied out before the poll slot is released.
function resultAt(entry, memory, slot) {
  const size = entry.keel_wasm_result_size() >>> 0
  if (!size) return
  const offset = slot + (entry.keel_wasm_result_offset() >>> 0)
  const view = new DataView(memory.buffer, offset, size)
  switch (entry.keel_wasm_result_kind()) {
    case 1: return Boolean(view.getUint8(0))
    case 8: return view.getInt8(0)
    case 16: return view.getInt16(0, true)
    case 32: return view.getInt32(0, true)
    case 64: return view.getBigInt64(0, true)
    case 132: return view.getFloat32(0, true)
    case 164: return view.getFloat64(0, true)
    default: return new Uint8Array(memory.buffer, offset, size).slice()
  }
}

export function bindHost(memory, stack, live, loadChunk, runtime, compile, hints, rtEnv = {}) {
  const pending = new Map(), decoder = new TextDecoder()
  // Let portable crypto load before the host supplies an entropy provider.
  rtEnv.keel_crypto_random_buffer = out => {
    if (!out) return -1
    if (!rtEnv.keel_bytes_capacity(out)) return 0
    const data = rtEnv.keel_bytes_data(out) >>> 0
    const length = Number(rtEnv.keel_bytes_len(out))
    new Uint8Array(memory.buffer, data, length).fill(0)
    rtEnv.keel_bytes_commit(out, 0n)
    return -3
  }
  rtEnv.keel_crypto_random_bytes = (out, len) => {
    const count = Number(len)
    if (count === 0) return 0
    if (!out) return -1
    new Uint8Array(memory.buffer, out >>> 0, count).fill(0)
    return -3
  }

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

  let scheduled
  function wake(waker) {
    const rt = runtime()
    rt.kova_wasm_wake(waker)
    scheduled ??= Promise.resolve().then(() => {
      scheduled = undefined
      for (;;) {
        try {
          if (!enter(rt.kova_wasm_step)) return
        } catch (error) {
          const slot = rt.keel_wasm_take_trap_slot() >>> 0
          if (!slot) throw error
          pending.get(slot)?.reject(error)
        }
      }
    })
  }

  const host = {
    chunk_ready(address) { return Number(Boolean(live[idAt(address)])) },
    chunk_wait(address, waker, slot) {
      const task = pending.get(slot >>> 0)
      loadChunk(idAt(address)).then(() => { wake(waker) }, error => {
        enter(() => runtime().keel_wasm_cancel(waker))
        throw error
      }).catch(error => task?.reject(error))
    },
    call_done(slot) { pending.get(slot >>> 0).done() },
  }

  return {
    prefetch(phase) {
      const ids = hints?.[phase]
      if (ids) return Promise.all(ids.filter(id => !live[id]).map(compile))
    },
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
      if (!entry.keel_wasm_start) return enter(entry.kova_fn_main)
      const slot = entry.keel_wasm_slot_alloc() >>> 0
      if (!slot) throw Error("Wasm call slot allocation failed")
      try {
        return await new Promise((resolve, reject) => {
          pending.set(slot, {done: () => resolve(resultAt(entry, memory, slot)), reject})
          try { enter(() => entry.keel_wasm_start(slot)) }
          catch (error) {
            runtime().keel_wasm_take_trap_slot()
            reject(error)
          }
        })
      } finally {
        pending.delete(slot)
        runtime().kova_wasm_free_bytes(slot)
      }
    },
  }
}
