// This is a core-module execution check, not a WASI component-host test.
import assert from "node:assert/strict"
import {readFile} from "node:fs/promises"

const [target, file] = process.argv.slice(2)
const clock = "wasi:clocks/monotonic-clock@0.2.0"
const module = await WebAssembly.compile(await readFile(file))
const imports = WebAssembly.Module.imports(module)
const host = {}
let calls = 0
if (target === "wasm32-wasip2" && imports.length) {
  assert.deepEqual(imports, [{module: clock, name: "now", kind: "function"}])
  host[clock] = {now() { calls++; return process.hrtime.bigint() }}
} else {
  assert.deepEqual(imports, [])
}
const {exports: api} = await WebAssembly.instantiate(module, host)
assert.equal(typeof api.owner_run, "function")
// Stay in the same instance so stale slots and nonconstant inputs matter.
for (const seed of [38n, 90n, 0n, 38n]) assert.equal(api.owner_run(seed), seed + 4n)
assert.equal(calls, 0, "disabled observation should not read the host clock")
console.log(JSON.stringify({target, imports, calls, invocations: 4}))
