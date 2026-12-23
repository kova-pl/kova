#!/usr/bin/env node
// verify_cmd: PYTHONPATH=. python3 -B -m unittest -v benchmarks.test_benchmark_discipline benchmarks.test_run_all_suites benchmarks.b7_json_string_cow.test_run benchmarks.b11_wasm_runtime.test_freestanding benchmarks.b11_wasm_runtime.test_run && git diff --check

import {readFileSync} from "node:fs"
import {performance} from "node:perf_hooks"
import {resolve} from "node:path"
import {pathToFileURL} from "node:url"

function parseArgs(argv) {
  const options = {}
  for (let index = 0; index < argv.length; index++) {
    const token = argv[index]
    if (!token.startsWith("--")) throw new Error(`unexpected argument: ${token}`)
    const key = token.slice(2)
    const value = argv[index + 1]
    if (value === undefined || value.startsWith("--")) throw new Error(`missing value for --${key}`)
    options[key] = value
    index++
  }
  return options
}

function numberOption(options, name, fallback) {
  const raw = options[name]
  if (raw === undefined) {
    if (fallback === undefined) throw new Error(`missing --${name}`)
    return fallback
  }
  const value = Number(raw)
  if (!Number.isSafeInteger(value) || value < 0) throw new Error(`invalid --${name}: ${raw}`)
  return value
}

function encodeValue(value) {
  if (typeof value === "bigint") return value.toString()
  if (typeof value === "number") {
    if (Number.isFinite(value)) return value
    return {non_finite: String(value)}
  }
  throw new Error(`unsupported exported value type: ${typeof value}`)
}

function loadWasm(path) {
  const started = performance.now()
  const bytes = readFileSync(path)
  const readMs = performance.now() - started
  return {bytes, readMs}
}

async function cold(options) {
  const path = resolve(options.module)
  const loaded = loadWasm(path)
  const compileStarted = performance.now()
  const module = await WebAssembly.compile(loaded.bytes)
  const compileMs = performance.now() - compileStarted
  const instantiateStarted = performance.now()
  const instance = await WebAssembly.instantiate(module)
  const instantiateMs = performance.now() - instantiateStarted
  const imports = WebAssembly.Module.imports(module).map(({module, name, kind}) => ({module, name, kind}))
  const exports = WebAssembly.Module.exports(module).map(({name, kind}) => ({name, kind}))
  let probe
  if (options["probe-export"] !== undefined) {
    const fn = instance.exports[options["probe-export"]]
    if (typeof fn !== "function") throw new Error(`missing probe export ${options["probe-export"]}`)
    probe = encodeValue(fn(...(options["probe-arg"] === undefined ? [] : [BigInt(options["probe-arg"])])))
  }
  return {
    mode: "cold",
    runtime: "node-v8",
    node: process.version,
    v8: process.versions.v8,
    raw_bytes: loaded.bytes.length,
    read_ms: loaded.readMs,
    compile_ms: compileMs,
    instantiate_ms: instantiateMs,
    total_ms: loaded.readMs + compileMs + instantiateMs,
    imports,
    exports,
    probe,
  }
}

function timedRounds(fn, iterations, rounds, warmup) {
  for (let index = 0; index < warmup; index++) fn(iterations)
  const samples = []
  for (let index = 0; index < rounds; index++) {
    const started = performance.now()
    const value = fn(iterations)
    samples.push({execution_ms: performance.now() - started, value: encodeValue(value)})
  }
  return samples
}

async function wasmRun(options) {
  const path = resolve(options.module)
  const loaded = loadWasm(path)
  const compileStarted = performance.now()
  const module = await WebAssembly.compile(loaded.bytes)
  const compileMs = performance.now() - compileStarted
  const instance = await WebAssembly.instantiate(module)
  const exportName = options.export
  if (exportName === undefined) throw new Error("missing --export")
  const fn = instance.exports[exportName]
  if (typeof fn !== "function") throw new Error(`missing WASM export ${exportName}`)
  const iterations = BigInt(options_iterations(options))
  const samples = timedRounds(
    value => fn(value),
    iterations,
    numberOption(options, "rounds", 1),
    numberOption(options, "warmup", 0),
  )
  if (options["stdout-only"] === "true") {
    return encodeValue(samples[0].value)
  }
  return {
    mode: "wasm-run",
    runtime: "node-v8",
    node: process.version,
    v8: process.versions.v8,
    compile_ms: compileMs,
    imports: WebAssembly.Module.imports(module).map(({module, name, kind}) => ({module, name, kind})),
    samples,
  }
}

function options_iterations(options) {
  const raw = options.iterations
  if (raw === undefined) throw new Error("missing --iterations")
  return raw
}

async function nativeRun(options) {
  const path = resolve(options.module)
  const module = await import(pathToFileURL(path).href)
  const workload = options.workload
  const fn = workload === "b" ? module.runCompute : workload === "c" ? module.mathKernel : undefined
  if (typeof fn !== "function") throw new Error(`module does not export workload ${workload}`)
  const iterations = BigInt(numberOption(options, "iterations"))
  const samples = timedRounds(
    fn,
    iterations,
    numberOption(options, "rounds", 1),
    numberOption(options, "warmup", 0),
  )
  return {
    mode: "native-run",
    runtime: "node-v8",
    node: process.version,
    v8: process.versions.v8,
    samples,
  }
}

async function main() {
  const options = parseArgs(process.argv.slice(2))
  let result
  if (options.mode === "cold") result = await cold(options)
  else if (options.mode === "wasm-run") result = await wasmRun(options)
  else if (options.mode === "native-run") result = await nativeRun(options)
  else throw new Error(`unknown --mode: ${options.mode}`)
  process.stdout.write(typeof result === "string" ? `${result}\n` : `${JSON.stringify(result)}\n`)
}

main().catch(error => {
  process.stderr.write(`${error.stack || error.message}\n`)
  process.exitCode = 1
})
