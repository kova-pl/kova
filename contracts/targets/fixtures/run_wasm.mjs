#!/usr/bin/env node

import {readFileSync} from "node:fs"

function fail(message) {
  process.stderr.write(`${message}\n`)
  process.exitCode = 1
}

function parseArgs(argv) {
  const options = {artifact: undefined, exportName: undefined, expectedReturn: 0}
  for (let index = 0; index < argv.length; index++) {
    const token = argv[index]
    if (!token.startsWith("--")) {
      if (options.artifact !== undefined) throw new Error(`unexpected argument: ${token}`)
      options.artifact = token
      continue
    }
    const value = argv[++index]
    if (value === undefined) throw new Error(`missing value for ${token}`)
    if (token === "--export") options.exportName = value
    else if (token === "--expect-return") options.expectedReturn = Number(value)
    else throw new Error(`unknown option: ${token}`)
  }
  if (options.artifact === undefined) throw new Error("missing WASM artifact")
  if (options.exportName === undefined) throw new Error("missing --export")
  if (!Number.isSafeInteger(options.expectedReturn)) throw new Error("invalid --expect-return")
  return options
}

async function main() {
  const options = parseArgs(process.argv.slice(2))
  const module = await WebAssembly.compile(readFileSync(options.artifact))
  const imports = WebAssembly.Module.imports(module)
  if (imports.length !== 0) {
    throw new Error(`reference probe must not import host functions: ${JSON.stringify(imports)}`)
  }
  const instance = await WebAssembly.instantiate(module, {})
  const fn = instance.exports[options.exportName]
  if (typeof fn !== "function") throw new Error(`missing WASM export ${options.exportName}`)
  const observed = fn()
  const numeric = typeof observed === "bigint" ? Number(observed) : observed
  if (!Number.isSafeInteger(numeric) || numeric !== options.expectedReturn) {
    throw new Error(`unexpected ${options.exportName} result: ${String(observed)}`)
  }
  process.stdout.write(`${JSON.stringify({
    runtime: "node-v8",
    export: options.exportName,
    imports: imports.length,
    return: numeric,
  })}\n`)
}

main().catch(error => fail(error.stack || error.message))
