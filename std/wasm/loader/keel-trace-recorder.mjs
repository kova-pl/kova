export function createTraceRecorder({symbols, buildId = symbols?.build_id,
  now = () => globalThis.performance.now()} = {}) {
  if (typeof buildId !== "string" || !buildId || (symbols && symbols.build_id !== buildId))
    throw new TypeError("trace requires a matching build_id")

  const origin = now()
  if (!Number.isFinite(origin)) throw new TypeError("trace clock must be finite")
  let lastTime = 0
  const time = () => {
    const elapsed = now() - origin
    if (!Number.isFinite(elapsed)) throw new TypeError("trace clock must be finite")
    return lastTime = Math.max(lastTime, elapsed)
  }
  const phases = [{name: "boot", start_ms: 0}]
  const hits = new Map()

  function hit(fnId, callerId) {
    const fn_id = fnId >>> 0
    const existing = hits.get(fn_id)
    if (existing) {
      existing.hit_count++
      return
    }
    const first_call_ms = time()
    const phase_index = phases.length - 1
    hits.set(fn_id, {fn_id, first_call_order: hits.size, first_call_ms,
      phase: phases[phase_index].name, phase_index, caller_fn_id: callerId >>> 0, hit_count: 1})
  }

  function markPhase(name) {
    if (typeof name !== "string" || !name.trim()) throw new TypeError("trace phase needs a name")
    const start_ms = time()
    const previous = phases.at(-1)
    if (previous.name === name) return
    previous.end_ms = start_ms
    phases.push({name, start_ms})
  }

  function exportTrace() {
    const end = time()
    return JSON.stringify({schema: "keel.wasm-trace.v1", build_id: buildId,
      phases: phases.map(phase => ({...phase, end_ms: phase.end_ms ?? end})),
      hits: [...hits.values()], total_unique_functions: hits.size}) + "\n"
  }

  function installBrowserGlobal(target = globalThis) {
    function downloadTrace() {
      const json = exportTrace()
      if (!target.document) return json
      const url = target.URL.createObjectURL(new target.Blob([json], {type: "application/json"}))
      try {
        const link = target.document.createElement("a")
        link.href = url
        link.download = "keel-wasm-trace.json"
        link.click()
      } finally {
        target.setTimeout(() => target.URL.revokeObjectURL(url), 0)
      }
      return json
    }
    return target.__keelTrace = {markPhase, exportTrace, downloadTrace}
  }

  return {imports: () => ({"keel:trace": {hit}}), markPhase, exportTrace, installBrowserGlobal}
}
