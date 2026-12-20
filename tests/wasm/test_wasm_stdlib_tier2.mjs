import assert from "node:assert/strict"
import {spawnSync} from "node:child_process"
import {existsSync} from "node:fs"
import {mkdtemp, readFile, rm, writeFile} from "node:fs/promises"
import {dirname, join, resolve} from "node:path"
import test from "node:test"
import {fileURLToPath} from "node:url"
import {gzipSync} from "node:zlib"

const root = fileURLToPath(new URL("../../", import.meta.url))
const buildDir = resolve(process.argv[2] ?? join(root, "build/wave-sprint-d-wasip2-stdlib"))
const wasmTarget = "wasm32-unknown-unknown"
const wasiTarget = "wasm32-wasip2"
const suffix = process.platform === "win32" ? ".exe" : ""
const monotonic = "wasi:clocks/monotonic-clock@0.2.0"
const wall = "wasi:clocks/wall-clock@0.2.0"
const random = "wasi:random/random@0.2.0"
const monotonicImport = `${monotonic}/now`
const wallImport = `${wall}/now`
const randomImport = `${random}/get-random-bytes`

function run(command, args, cwd, expected = 0) {
  const child = spawnSync(command, args, {
    cwd, encoding: "utf8", timeout: 60_000,
    env: {...process.env, TMPDIR: cwd, TMP: cwd, TEMP: cwd,
      KEEL_GLOBAL_CACHE_DIR: join(cwd, "cas"), KEEL_LOCAL_CACHE_DIR: join(cwd, "local")},
  })
  assert.ifError(child.error)
  const message = `${command} ${args.join(" ")}\n${child.stdout}${child.stderr}`
  if (expected === "failure") {
    assert.ok(child.status > 0 && child.signal === null, message)
  } else {
    assert.equal(child.status, expected, message)
  }
  return child
}

function cacheValue(cache, key) {
  const entry = cache.split(/\r?\n/).find(line => line.startsWith(`${key}:`))
  if (!entry) return undefined
  const path = entry.slice(entry.indexOf("=") + 1)
  return path.endsWith("-NOTFOUND") ? undefined : path
}

function tool(name, siblingDir) {
  const candidate = siblingDir && join(siblingDir, name + suffix)
  return candidate && existsSync(candidate) ? candidate : name
}

async function loadModule(path, imports = []) {
  const module = await WebAssembly.compile(await readFile(path))
  const actual = WebAssembly.Module.imports(module).map(({module, name, kind}) => {
    assert.equal(kind, "function")
    return `${module}/${name}`
  })
  assert.deepEqual(actual.sort(), [...imports].sort())
  return module
}

const float = new DataView(new ArrayBuffer(8))
const signBit = 1n << 63n

function floatBits(value) {
  float.setFloat64(0, value)
  return float.getBigUint64(0)
}

function fromBits(bits) {
  float.setBigUint64(0, bits)
  return float.getFloat64(0)
}

function orderedBits(x) {
  const bits = floatBits(x)
  return bits & signBit ? signBit - (bits ^ signBit) : signBit + bits
}

function compareMath(wasm, name, args, expected) {
  const actual = wasm[name](...args)
  if (Object.is(actual, expected)) return
  const label = `${name}(${args.map(x => Object.is(x, -0) ? "-0" : x).join(", ")})`
  if (!Number.isFinite(expected) || expected === 0 || actual === 0) {
    assert.ok(Object.is(actual, expected), `${label}: expected ${expected}, got ${actual}`)
    return
  }
  assert.ok(Number.isFinite(actual), `${label}: expected ${expected}, got ${actual}`)
  const ulps = orderedBits(actual) - orderedBits(expected)
  const normal = Math.abs(expected) >= 2 ** -1022
  const maxUlps = normal ? 5n : 1n
  assert.ok(ulps >= -maxUlps && ulps <= maxUlps, `${label}: ${ulps} ULP for ${actual} vs ${expected}`)
  if (normal) {
    assert.ok(Math.abs((actual - expected) / expected) <= 1e-15, label)
  }
}

function copySign(x, y) {
  return fromBits((floatBits(x) & (signBit - 1n)) | (floatBits(y) & signBit))
}

function roundAway(x) {
  return copySign(Math.round(Math.abs(x)), x)
}

function powReference(x, y) {
  // C libm specifies these identities. JavaScript returns NaN.
  if (x === 1 || (x === -1 && Math.abs(y) === Infinity)) return 1
  return Math.pow(x, y)
}

function verifyMath(wasm) {
  assert.equal(floatBits(wasm.pow(0.6191169779940017, -1480.3761849972511)), 0x7feffffffffffffen)
  assert.equal(floatBits(wasm.pow(0.6708813931222591, 1866.7395783264942)), 0x0000000000000001n)
  assert.equal(floatBits(wasm.pow(32, -215)), 0x0000000000000000n)
  assert.equal(floatBits(wasm.hypot(Number.MAX_VALUE, Number.MAX_VALUE * 2 ** -26)), 0x7ff0000000000000n)
  assert.equal(floatBits(wasm.hypot(1.7976931348622876e308, 3.1864997781784966e301)), 0x7fefffffffffffffn)
  assert.equal(floatBits(wasm.hypot(Number.MAX_VALUE, 0)), 0x7fefffffffffffffn)
  assert.equal(floatBits(wasm.hypot(Infinity, NaN)), 0x7ff0000000000000n)

  // MPFR references rounded to binary64, including both sides of the
  // trigonometric reduction cutoff and the exponential range boundaries.
  for (const [name, args, bits] of [
    ["sin", [Number.MAX_VALUE], 0x3f7452fc98b34e97n],
    ["cos", [524287.99999999994], 0x3fef8c1986cbbf43n],
    ["cos", [524288], 0x3fef8c1986ca67fan],
    ["tan", [468032.31861845823], 0x3ff83407428a39a6n],
    ["exp", [709.782712893384], 0x7fefffffffffff2an],
    ["exp", [-745.1332191019411], 1n],
    ["exp2", [-1074.5], 1n],
    ["exp2", [-1075], 0n],
    ["log", [1 + 2 ** -52], 0x3cafffffffffffffn],
    ["pow", [1 + 2 ** -52, 2 ** 60], 0x57041c7a8814be19n],
    ["atan2", [-0.6868115030801452, 1.5330380438130304], 0xbfdaf4dc8e0a6d62n],
  ]) {
    compareMath(wasm, name, args, fromBits(bits))
  }

  const unary = {
    sin: Math.sin, cos: Math.cos, tan: Math.tan,
    asin: Math.asin, acos: Math.acos, atan: Math.atan,
    exp: Math.exp, exp2: x => 2 ** x, log: Math.log, log2: Math.log2, log10: Math.log10,
    sqrt: Math.sqrt, floor: Math.floor, ceil: Math.ceil, round: roundAway,
    trunc: Math.trunc, fabs: Math.abs, cbrt: Math.cbrt,
    sinh: Math.sinh, cosh: Math.cosh, tanh: Math.tanh,
  }
  const binary = {atan2: Math.atan2, pow: powReference, copysign: copySign, fmod: (x, y) => x % y,
    hypot: Math.hypot}
  const inputs = [
    NaN, Infinity, -Infinity, 0, -0, Number.MIN_VALUE, -Number.MIN_VALUE,
    2 ** -1022, -(2 ** -1022), Number.MAX_VALUE, -Number.MAX_VALUE,
    -1075, -1074, -1022, -746, -745, -710, -709, 709, 710, 711, 1023, 1024,
    -1, 1, -2, 2, -0.5, 0.5, -1.5, 1.5, 2 ** 52 - 0.5,
    ...[1, 0.5, Math.PI / 4, Math.PI / 2, Math.PI, 1e20, 1e100, 1e300].flatMap(x => {
      const bits = floatBits(x)
      const below = fromBits(bits - 1n), above = fromBits(bits + 1n)
      return [below, x, above, -below, -x, -above]
    }),
  ]
  for (const [name, reference] of Object.entries(unary)) {
    for (const x of inputs) compareMath(wasm, name, [x], reference(x))
  }
  for (const [name, reference] of Object.entries(binary)) {
    for (const x of inputs) {
      for (const y of inputs) compareMath(wasm, name, [x, y], reference(x, y))
    }
  }

  // Exercise the full exponent range and intervals important for reduction
  // accuracy, including near-unity bases with large exponents.
  let state = 0x8ec9a147
  function randomWord() {
    state ^= state << 13
    state ^= state >>> 17
    state ^= state << 5
    return state >>> 0
  }
  const unit = () => randomWord() / 2 ** 32
  const signedUnit = () => unit() * 2 - 1
  const randomDouble = () => fromBits(BigInt(randomWord()) << 32n | BigInt(randomWord()))
  for (let i = 0; i < 4096; i++) {
    const x = randomDouble(), y = randomDouble()
    for (const [name, reference] of Object.entries(unary)) {
      compareMath(wasm, name, [x], reference(x))
    }
    for (const [name, reference] of Object.entries(binary)) {
      compareMath(wasm, name, [x, y], reference(x, y))
    }
    const angle = signedUnit(), exponential = signedUnit() * 746
    const base = 1 + signedUnit() * 2 ** -16, exponent = signedUnit() * 2 ** 26
    compareMath(wasm, "asin", [angle], Math.asin(angle))
    compareMath(wasm, "acos", [angle], Math.acos(angle))
    compareMath(wasm, "hypot", [angle, exponential], Math.hypot(angle, exponential))
    for (const name of ["exp", "sinh", "cosh", "tanh"]) {
      compareMath(wasm, name, [exponential], Math[name](exponential))
    }
    compareMath(wasm, "pow", [base, exponent], Math.pow(base, exponent))
  }
}

async function verifyNativeMath(work, compiler, targets, objdump, stage1) {
  const source = join(work, "native-math.kova")
  const nativeMath = [
    ["native_sqrt", "sqrt", "f64.sqrt", [[[81], 9], [[-0], -0], [[-1], NaN]]],
    ["native_floor", "floor", "f64.floor", [[[-1.5], -2], [[-0], -0]]],
    ["native_ceil", "ceil", "f64.ceil", [[[1.5], 2], [[-0.5], -0]]],
    ["native_round", "round", "f64.copysign",
      [[[-2.5], -3], [[-0.25], -0], [[Infinity], Infinity]]],
    ["native_abs", "abs_f64", "f64.abs", [[[-3.5], 3.5], [[-0], 0]]],
    ["native_min", "min_f64", "f64.min", [[[1, -2], -2], [[0, -0], -0], [[NaN, 1], NaN]]],
    ["native_max", "max_f64", "f64.max", [[[1, -2], 1], [[-0, 0], 0], [[1, NaN], NaN]]],
  ]
  const ops = nativeMath.flatMap(([symbol, fn, , cases]) => {
    const [args] = cases[0]
    const params = ["x", "y"].slice(0, args.length)
    const signature = params.map(param => `${param}: f64`).join(", ")
    const expression = stage1 && ["sqrt", "floor", "ceil", "round"].includes(fn)
      ? `x.${fn}()` : `unsafe { ${fn}(${params.join(", ")}) }`
    return [
      `@export("${symbol}")\nfn ${symbol}(${signature}) -> f64 {`,
      `    return ${expression}`,
      "}",
    ]
  })
  await writeFile(source, [
    stage1 ? "import std.math.{FloatMath, abs_f64, min_f64, max_f64}"
      : "import std.math.{sqrt, floor, ceil, round, abs_f64, min_f64, max_f64}",
    ...ops,
    "",
  ].join("\n"))
  for (const target of targets) {
    const wasmPath = join(work, `native-math-${target}.wasm`)
    run(compiler, ["build", source, `--target=${target}`, "--wasm-chunks=single", "-O0", "-o", wasmPath], work)
    const {exports} = await WebAssembly.instantiate(await loadModule(wasmPath))
    const {stdout} = run(objdump, ["-d", wasmPath], work)
    for (const [symbol, , opcode, cases] of nativeMath) {
      for (const [args, expected] of cases) {
        assert.equal(exports[symbol](...args), expected, `${target} ${symbol}`)
      }
      assert.match(stdout, new RegExp(`\\b${opcode}\\b`), target)
    }
    const firstNaN = fromBits(0x7ff8000000000042n)
    const secondNaN = fromBits(0xfff8000000000001n)
    assert.equal(floatBits(exports.native_min(firstNaN, secondNaN)), floatBits(firstNaN))
    assert.equal(floatBits(exports.native_max(1, secondNaN)), floatBits(secondNaN))
  }
}

async function verifyLinkedMath(work, compiler, clang, objdump, wasmFlags, stage1) {
  const object = join(work, "linked-math.o")
  const cSource = join(work, "linked-math.c")
  const source = join(work, "linked-math.kova")
  const wasmPath = join(work, "linked-math.wasm")
  await writeFile(cSource, `
static int calls;
${stage1 ? `double sqrt(double value) {
    calls += 1;
    return value + 2000.0;
}` : ""}
float sqrtf(float value) {
    calls += 1;
    return value + 1000.0f;
}
int linked_math_calls(void) { return calls; }
`)
  await writeFile(source, `
import std.math.{${stage1 ? "FloatMath" : "sqrt"}}

${stage1 ? 'extern "C" fn sqrt(value: f64) -> f64' : ""}
extern "${stage1 ? "C" : "c"}" fn sqrtf(value: f32) -> f32
extern "${stage1 ? "C" : "c"}" fn linked_math_calls() -> i32

@export("linked_sqrtf")
fn linked_sqrtf(value: f32) -> f32 {
    return unsafe { sqrtf(value) }
}
@export("linked_calls")
fn linked_calls() -> i32 {
    return unsafe { linked_math_calls() }
}
@export("native_sqrt")
fn native_sqrt(value: f64) -> f64 {
    return ${stage1 ? "value.sqrt()" : "unsafe { sqrt(value) }"}
}
${stage1 ? `@export("linked_sqrt")
fn linked_sqrt(value: f64) -> f64 {
    return unsafe { sqrt(value) }
}
fn main() -> i64 {
    assert_msg(unsafe { sqrt(81.0) } == 2081.0, "linked sqrt with constant input")
    assert_msg(unsafe { sqrtf(81.0) } == 1081.0, "linked sqrtf with constant input")
    assert_msg((81.0).sqrt() == 9.0, "FloatMath.sqrt with constant input")
    assert_eq(unsafe { linked_math_calls() }, 2)
    return 0
}` : ""}
`)
  run(clang, [...wasmFlags, "-c", cSource, "-o", object], work)
  run(compiler, ["build", source, `--target=${wasmTarget}`, "--wasm-chunks=single", "-O0",
    `--link-lib=${object}`, "--link-lib=--export=linked_math_calls", "-o", wasmPath], work)
  const {exports} = await WebAssembly.instantiate(await loadModule(wasmPath))
  if (stage1) assert.equal(exports.linked_sqrt(81), 2081)
  assert.equal(exports.linked_sqrtf(81), 1081)
  assert.equal(exports.linked_calls(), stage1 ? 2 : 1)
  assert.equal(exports.native_sqrt(81), 9)
  assert.equal(exports.linked_calls(), stage1 ? 2 : 1)
  const {stdout} = run(objdump, ["-d", wasmPath], work)
  assert.match(stdout, /\bf64\.sqrt\b/, wasmTarget)
  assert.doesNotMatch(stdout, /\bf32\.sqrt\b/, wasmTarget)
  if (stage1) {
    const nativeObject = join(work, "linked-math-native.o")
    run(clang, ["-std=c11", "-fno-builtin", "-c", cSource, "-o", nativeObject], work)
    for (const opt of ["-O0", "-O2"]) {
      run(compiler, ["run", source, opt, `--link-lib=${nativeObject}`], work)
    }
  }
}

function wasm64Probe() {
  return Uint8Array.of(
    0, 97, 115, 109, 1, 0, 0, 0,
    4, 4, 1, 0x70, 0x04, 0, // One 64-bit funcref table.
    5, 3, 1, 0x04, 1,       // One 64-bit memory.
  )
}

async function instantiateWasi(module) {
  let wasm
  const state = {ticks: 0n, seconds: 4_294_967_300n, nanoseconds: 123_456_789, lengths: []}
  const imports = {
    [monotonic]: {now() {
      state.ticks += 10n
      return state.ticks
    }},
    [wall]: {now(result) {
      assert.equal(result % 8, 0)
      const datetime = new DataView(wasm.memory.buffer, result, 16)
      datetime.setBigUint64(0, state.seconds, true)
      datetime.setUint32(8, state.nanoseconds, true)
    }},
    [random]: {"get-random-bytes"(length, result) {
      assert.equal(typeof length, "bigint")
      assert.equal(result % 4, 0)
      const count = Number(length)
      state.lengths.push(count)
      if (state.lengths.length === state.missingListAt) return
      const returned = state.lengths.length === state.shortListAt ? 31 : count
      const ptr = wasm.cabi_realloc(0, 0, 1, returned)
      state.lastList = {ptr, returned}
      const bytes = new Uint8Array(wasm.memory.buffer, ptr, returned)
      for (let i = 0; i < returned; ++i) bytes[i] = (i + 1) % 256
      const list = new DataView(wasm.memory.buffer, result, 8)
      list.setUint32(0, ptr, true)
      list.setUint32(4, returned, true)
    }},
  }
  wasm = (await WebAssembly.instantiate(module, imports)).exports
  return {wasm, state}
}

async function verifyWasiShim(path) {
  const module = await loadModule(path, [monotonicImport, wallImport, randomImport])
  const {wasm, state} = await instantiateWasi(module)
  state.ticks = 2n ** 63n
  assert.equal(BigInt.asUintN(64, wasm.keel_monotonic_now_ns()), 2n ** 63n + 10n)
  assert.equal(BigInt.asUintN(64, wasm.keel_monotonic_now_ns()), 2n ** 63n + 20n)
  assert.equal(wasm.keel_wall_now_ns(), 4_294_967_300_123_456_789n)
  state.seconds = 9_223_372_036n
  state.nanoseconds = 854_775_806
  assert.equal(wasm.keel_wall_now_ns(), 2n ** 63n - 2n)
  ++state.nanoseconds
  assert.equal(wasm.keel_wall_now_ns(), 2n ** 63n - 1n)
  ++state.nanoseconds
  assert.equal(wasm.keel_wall_now_ns(), 2n ** 63n - 1n)
  state.seconds = 2n ** 64n - 1n
  assert.equal(wasm.keel_wall_now_ns(), 2n ** 63n - 1n)

  const ptr = wasm.cabi_realloc(0, 0, 64, 3)
  assert.equal(ptr % 64, 0)
  new Uint8Array(wasm.memory.buffer, ptr, 3).set([7, 8, 9])
  const grown = wasm.cabi_realloc(ptr, 3, 64, 80_000)
  assert.equal(grown % 64, 0)
  assert.deepEqual(new Uint8Array(wasm.memory.buffer, grown, 3), Uint8Array.of(7, 8, 9))
  const shrunk = wasm.cabi_realloc(grown, 80_000, 64, 2)
  assert.equal(shrunk % 64, 0)
  assert.deepEqual(new Uint8Array(wasm.memory.buffer, shrunk, 2), Uint8Array.of(7, 8))
  const empty = wasm.cabi_realloc(shrunk, 2, 64, 0)
  assert.equal(empty % 64, 0)
  const fromEmpty = wasm.cabi_realloc(empty, 0, 64, 1)
  wasm.cabi_realloc(fromEmpty, 1, 64, 0)

  assert.equal(wasm.keel_crypto_random_buffer(0n), -1)
  const emptyBuffer = wasm.keel_bytes_create_owned(0n)
  assert.notEqual(emptyBuffer, 0n)
  assert.equal(wasm.keel_crypto_random_buffer(emptyBuffer), 0)
  assert.equal(wasm.keel_bytes_len(emptyBuffer), 0n)
  wasm.keel_bytes_destroy(emptyBuffer)
}

async function verifyBoundedWasiRandom(module) {
  const {wasm, state} = await instantiateWasi(module)
  const count = 70_001
  const buffer = wasm.keel_bytes_create_owned(BigInt(count))
  assert.notEqual(buffer, 0n)
  const data = wasm.keel_bytes_data(buffer)
  assert.equal(wasm.keel_crypto_random_buffer(buffer), 0)
  assert.equal(wasm.keel_bytes_len(buffer), BigInt(count))
  const chunks = state.lengths.slice()
  assert.ok(chunks.length > 1 && chunks.every(length => length > 0 && length <= 4096))
  assert.equal(chunks.reduce((sum, length) => sum + length, 0), count)
  assert.deepEqual(new Uint8Array(wasm.memory.buffer, data, count),
    Uint8Array.from(chunks.flatMap(length => Array.from({length}, (_, i) => (i + 1) % 256))))

  for (const failure of ["shortListAt", "missingListAt"]) {
    state[failure] = state.lengths.length + 2
    new Uint8Array(wasm.memory.buffer, data, count).fill(0xa5)
    assert.equal(wasm.keel_crypto_random_buffer(buffer), -2)
    assert.equal(state.lengths.length, state[failure])
    assert.equal(wasm.keel_bytes_len(buffer), 0n)
    assert.deepEqual(new Uint8Array(wasm.memory.buffer, data, count), new Uint8Array(count))
    const {ptr, returned} = state.lastList
    assert.deepEqual(new Uint8Array(wasm.memory.buffer, ptr, returned), new Uint8Array(returned))
  }
  wasm.keel_bytes_destroy(buffer)
}

function verifyAlignedAlloc(wasm, {wasm64}) {
  const toSize = wasm64 ? value => BigInt(value) : value => Number(value)
  const toUnsigned = wasm64 ? value => BigInt.asUintN(64, value) : value => value >>> 0
  const zero = toSize(0)
  const minAlign = toSize(16)
  const sizeMax = wasm64 ? (1n << 64n) - 1n : 0xffffffff
  const maxPow2 = wasm64 ? (1n << 63n) : 0x80000000
  const maxPageBytes = wasm64 ? ((1n << 64n) - 65536n) : 0xffff0000
  const expectedType = wasm64 ? "bigint" : "number"

  const alloc = (alignment, size) => {
    const ptr = wasm.keel_wasm_aligned_alloc(alignment, size)
    assert.equal(typeof ptr, expectedType)
    return toUnsigned(ptr)
  }

  const baseline = alloc(minAlign, toSize(64))
  assert.notEqual(baseline, zero)
  assert.equal(baseline % minAlign, zero)
  new Uint8Array(wasm.memory.buffer, Number(baseline), 64).fill(0x5a)

  for (const invalidAlignment of [
    toSize(0), toSize(3), toSize(5), toSize(6), toSize(12), toSize(15),
    toSize(17), toSize(24), toSize(48), toSize(96), sizeMax,
  ]) {
    assert.equal(alloc(invalidAlignment, toSize(16)), zero, `alignment=${invalidAlignment} size=16`)
    assert.equal(alloc(invalidAlignment, zero), zero, `alignment=${invalidAlignment} size=0`)
  }

  for (const [alignment, size] of [
    [minAlign, sizeMax],
    [minAlign, wasm64 ? sizeMax - 15n : sizeMax - 15],
    [minAlign, wasm64 ? sizeMax - 31n : sizeMax - 31],
    [toSize(64), wasm64 ? sizeMax - 64n : sizeMax - 64],
    [toSize(4096), wasm64 ? sizeMax - 4096n : sizeMax - 4096],
    [maxPow2, toSize(1)],
    [maxPow2, maxPow2],
    [minAlign, maxPageBytes],
    [toSize(4096), maxPageBytes],
  ]) {
    assert.equal(alloc(alignment, size), zero, `overflow alignment=${alignment} size=${size}`)
  }

  const held = []
  for (const smallAlignment of [toSize(1), toSize(2), toSize(4), toSize(8)]) {
    const ptr = alloc(smallAlignment, toSize(32))
    assert.notEqual(ptr, zero, `small alignment=${smallAlignment}`)
    assert.equal(ptr % minAlign, zero, `small alignment=${smallAlignment} promoted to 16`)
    new Uint8Array(wasm.memory.buffer, Number(ptr), 32).fill(Number(smallAlignment))
    held.push({ptr, len: 32, fill: Number(smallAlignment)})
  }

  for (const [alignment, size] of [
    [toSize(16), toSize(24)],
    [toSize(32), toSize(48)],
    [toSize(64), toSize(128)],
    [toSize(4096), toSize(512)],
    [toSize(4096), toSize(70_000)],
  ]) {
    const ptr = alloc(alignment, size)
    assert.notEqual(ptr, zero, `alignment=${alignment} size=${size}`)
    assert.equal(ptr % alignment, zero, `alignment=${alignment} satisfied`)
    const len = Number(size)
    const view = new Uint8Array(wasm.memory.buffer, Number(ptr), len)
    view[0] = 0xa1
    view[len - 1] = 0x1a
    held.push({ptr, len, first: 0xa1, last: 0x1a})
  }

  for (const alignment of [toSize(1), toSize(8), toSize(16), toSize(64), toSize(4096)]) {
    const ptr = alloc(alignment, zero)
    assert.notEqual(ptr, zero, `zero-size alignment=${alignment}`)
    const expectedAlign = alignment < minAlign ? minAlign : alignment
    assert.equal(ptr % expectedAlign, zero, `zero-size alignment=${alignment} satisfied`)
    new Uint8Array(wasm.memory.buffer, Number(ptr), 1)[0] = 0x7f
    wasm.free(ptr)
  }

  assert.deepEqual(new Uint8Array(wasm.memory.buffer, Number(baseline), 64), new Uint8Array(64).fill(0x5a))
  for (const entry of held) {
    const view = new Uint8Array(wasm.memory.buffer, Number(entry.ptr), entry.len)
    if (entry.fill !== undefined) {
      assert.deepEqual(view, new Uint8Array(entry.len).fill(entry.fill))
    } else {
      assert.equal(view[0], entry.first)
      assert.equal(view[entry.len - 1], entry.last)
    }
    wasm.free(entry.ptr)
  }
  wasm.free(baseline)

  const m = toUnsigned(wasm.malloc(toSize(40)))
  assert.notEqual(m, zero)
  assert.equal(m % minAlign, zero)
  new Uint8Array(wasm.memory.buffer, Number(m), 40).fill(0x33)
  const grown = toUnsigned(wasm.realloc(m, toSize(128)))
  assert.notEqual(grown, zero)
  assert.equal(grown % minAlign, zero)
  assert.deepEqual(new Uint8Array(wasm.memory.buffer, Number(grown), 40), new Uint8Array(40).fill(0x33))
  wasm.free(grown)

  const zeroed = toUnsigned(wasm.calloc(toSize(16), toSize(8)))
  assert.notEqual(zeroed, zero)
  assert.equal(zeroed % minAlign, zero)
  assert.deepEqual(new Uint8Array(wasm.memory.buffer, Number(zeroed), 128), new Uint8Array(128))
  wasm.free(zeroed)

  assert.equal(toUnsigned(wasm.calloc(sizeMax, toSize(2))), zero)
}

async function verifyExhaustedWasiRandom(module) {
  const {wasm, state} = await instantiateWasi(module)
  const count = 70_001
  const buffer = wasm.keel_bytes_create_owned(BigInt(count))
  assert.notEqual(buffer, 0n)
  const blocks = []
  for (let ptr; (ptr = wasm.keel_wasm_aligned_alloc(1, 4096));) blocks.push(ptr)
  assert.equal(wasm.memory.buffer.byteLength, 393_216)
  const data = new Uint8Array(wasm.memory.buffer, wasm.keel_bytes_data(buffer), count)
  wasm.keel_bytes_commit(buffer, 10n)
  data.fill(0xa5)
  assert.doesNotThrow(() => assert.equal(wasm.keel_crypto_random_buffer(buffer), -2))
  assert.equal(wasm.keel_bytes_len(buffer), 0n)
  assert.deepEqual(data, new Uint8Array(count))
  assert.deepEqual(state.lengths, [])
  for (const ptr of blocks) wasm.cabi_realloc(ptr, 4096, 1, 0)
  wasm.keel_bytes_destroy(buffer)
}

const pureFixture = `
import std.collections.{Vec}
import x.decimal.{Decimal}
import std.math.{FloatMath, total_cmp_f64}
import std.rand.{Rng}
import std.time.{Duration, DateTime}

fn decimal_formats_as(value: Decimal, expected: String) -> bool {
    let text = value.to_str()
    if text.len != expected.len() { return false }
    for index in 0..text.len {
        if text.bytes[index] != expected[index] { return false }
    }
    return true
}

fn main() -> i64 {
    if (81.0).sqrt() != 9.0 || (0.0).sin() != 0.0 || (2.0).pow(10.0) != 1024.0 {
        return 1
    }
    if total_cmp_f64(-0.0, 0.0) != -1 { return 2 }
    let decimal = Decimal.from_str("42.010") catch { return 3 }
    let one = Decimal.from_str("1") catch { return 4 }
    let product = decimal.checked_mul(one) catch { return 5 }
    if !decimal_formats_as(product, "42.010") { return 6 }
    let sum = product.checked_add(one) catch { return 7 }
    if !decimal_formats_as(sum, "43.010") { return 8 }
    let mut rng = Rng.seeded(1)
    let items = Vec[i64].new()
    defer items.drop()
    rng.shuffle_i64(items)
    if items.len() != 0 { return 13 }
    items.push(42)
    rng.shuffle_i64(items)
    if items.len() != 1 || (items.get(0) ?? 0) != 42 { return 14 }
    if rng.next_u64() != 0xb3f2af6d0fc710c5 { return 9 }
    if Duration.from_micros(-1500).as_millis() != -1 { return 10 }
    let calendar = DateTime.parse_rfc3339("2000-02-29T23:59:59.123Z") catch { return 11 }
    if calendar.format_rfc3339() != "2000-02-29T23:59:59.123Z" { return 12 }
    return 0
}
`

const servicesFixture = `
import std.rand.{Csprng}
import std.time.{Instant, unix_now_ms}

fn main() -> i64 {
    let instant = Instant.now()
    let Some(future) = instant.checked_add_ns(3000000000) else { return 1 }
    if future.elapsed_ns() != 0 { return 2 }
    if unix_now_ms() < 1600000000000 { return 3 }
    let random = Csprng.bytes(10) catch { return 4 }
    defer random.drop()
    if random.len() != 10 { return 5 }
    Csprng.fill(random) catch { return 6 }
    if random.len() != 10 { return 7 }
    let _ = Csprng.next_u64() catch { return 8 }
    return 0
}
`

const uuidFixture = `
import std.rand.{Rng}
import std.uuid.{Uuid, Ulid}

fn main() -> i64 {
    let seeded = Uuid.v4_seeded(1)
    if seeded.version() != 4 || seeded.variant() != 2 { return 1 }
    let (from_rng, _) = Uuid.v4_with_rng(Rng.seeded(1))
    if !from_rng.eq(seeded) { return 2 }
    let v7 = Uuid.v7_at(1469918176385, 0xabc, 0x123456789abcdef)
    if v7.to_string() != "01563df3-6481-7abc-8123-456789abcdef" { return 3 }
    let parsed = Uuid.parse(v7.to_simple()) catch { return 4 }
    if !parsed.eq(v7) { return 5 }
    let ulid = Ulid.from_parts(1469918176385, 0x1234, 0x56789abcdef01234)
    if ulid.to_string() != "01ARYZ6S4128T5CY4TQKFF04HM" { return 6 }
    let parsed_ulid = Ulid.parse(ulid.to_string()) catch { return 7 }
    if !parsed_ulid.eq(ulid) { return 8 }
    return 0
}
`

const uuidServicesFixture = `
import std.uuid.{Uuid, Ulid}

fn main() -> i64 {
    let v4 = Uuid.v4() catch { return 1 }
    if v4.version() != 4 || v4.variant() != 2 { return 2 }
    let v7 = Uuid.v7() catch { return 3 }
    if (v7.timestamp_ms() ?? 0) < 1600000000000 { return 4 }
    let ulid = Ulid.generate() catch { return 5 }
    if ulid.timestamp_ms() < 1600000000000 { return 6 }
    return 0
}
`

async function verifyFixture(work, compiler, name, imports) {
  const source = join(work, `${name}.kova`)
  const executable = join(work, name + suffix)
  run(compiler, ["build", source, "-o", executable], work)
  run(executable, [], work)
  const wasmPath = join(work, `${name}.wasm`)
  run(compiler, ["build", source, `--target=${wasiTarget}`, "--wasm-chunks=single", "-o", wasmPath], work)
  const {wasm, state} = await instantiateWasi(await loadModule(wasmPath, imports))
  assert.equal(wasm.keel_fn_main(), 0n, `${name} fixture`)
  return state
}

test("Tier 2 WebAssembly stdlib", async t => {
  const work = await mkdtemp(join(buildDir, "wasm-stdlib-tier2-"))
  t.after(() => rm(work, {recursive: true, force: true}))
  const cache = await readFile(join(buildDir, "CMakeCache.txt"), "utf8")
  const clang = process.env.KEEL_WASM_CLANG ?? cacheValue(cache, "KEEL_WASM_CLANG") ?? "clang"
  const lldConfig = cacheValue(cache, "LLD_DIR")
  const linker = process.env.KEEL_WASM_LD ?? tool("wasm-ld", lldConfig && resolve(lldConfig, "../../../bin"))
  const strip = process.env.KEEL_LLVM_STRIP ?? tool("llvm-strip", dirname(clang))
  const objdump = tool("llvm-objdump", dirname(clang))
  const mathObject = join(work, "rt_wasm_math.o")
  const wasmFlags = [`--target=${wasmTarget}`, "-std=c11", "-ffreestanding", "-fno-builtin", "-Oz",
    "-Wall", "-Wextra", "-Werror", "-pedantic", "-ffunction-sections", "-fdata-sections"]
  await t.test("freestanding math and stripped size budgets", async t => {
    const stripped = join(work, "rt_wasm_math.stripped.o")
    const wasmPath = join(work, "math.wasm")
    run(clang, [...wasmFlags, "-c", join(root, "runtime/native/rt_wasm_math.c"), "-o", mathObject], work)
    run(strip, ["--strip-all", "-o", stripped, mathObject], work)
    const size = gzipSync(await readFile(stripped), {level: 9}).length
    t.diagnostic(`stripped rt_wasm_math.o gzip size is ${size} bytes`)
    assert.ok(size <= 4_500, `${size} bytes exceeds the 4.5 KB binary32 and binary64 object budget`)

    // Keep the original size cap for clients of the existing binary64 API.
    const binary64 = ["sin", "cos", "tan", "asin", "acos", "atan", "atan2", "sinh", "cosh", "tanh",
      "exp", "exp2", "log", "log2", "log10", "pow", "sqrt", "cbrt", "hypot", "fmod", "fabs",
      "floor", "ceil", "trunc", "round", "copysign"]
    run(linker, ["--no-entry", "--gc-sections", "--strip-all", ...binary64.map(name => `--export=${name}`),
      mathObject, "-o", wasmPath], work)
    const binary64Size = gzipSync(await readFile(wasmPath), {level: 9}).length
    t.diagnostic(`linked binary64 math gzip size is ${binary64Size} bytes`)
    assert.ok(binary64Size <= 3_500, `${binary64Size} bytes exceeds the 3.5 KB binary64 budget`)
    const {exports} = await WebAssembly.instantiate(await loadModule(wasmPath))
    verifyMath(exports)
  })
  await t.test("canonical WASIp2 clock, randomness and allocator ABI", async () => {
    const wasiObject = join(work, "rt_wasip2.o")
    const wasmPath = join(work, "wasi-shim.wasm")
    run(clang, [...wasmFlags, `-I${join(root, "runtime/abi/include")}`, "-c",
      join(root, "runtime/native/rt_wasip2.c"), "-o", wasiObject], work)
    const exports = ["keel_monotonic_now_ns", "keel_wall_now_ns", "keel_crypto_random_buffer",
      "keel_bytes_create_owned", "keel_bytes_destroy", "keel_bytes_len", "keel_bytes_data"]
    const linkArgs = ["--no-entry", ...exports.map(name => `--export=${name}`), wasiObject,
      ...["bytes", "micro"].map(pack => join(buildDir, `libkeel_rt_${pack}_wasm32.a`))]
    run(linker, [...linkArgs, "-o", wasmPath], work)
    await verifyWasiShim(wasmPath)
    const cappedPath = join(work, "wasi-shim-capped.wasm")
    run(linker, [...linkArgs, "--max-memory=393216", "--export=keel_wasm_aligned_alloc",
      "--export=keel_bytes_commit", "-o", cappedPath], work)
    const capped = await loadModule(cappedPath, [monotonicImport, wallImport, randomImport])
    await verifyBoundedWasiRandom(capped)
    await verifyExhaustedWasiRandom(capped)
  })
  await t.test("wasm32 aligned allocator ABI validation and overflow bounds", async () => {
    const wasmPath = join(work, "allocator-wasm32.wasm")
    const allocExports = ["keel_wasm_aligned_alloc", "malloc", "calloc", "realloc", "free"]
    run(linker, [
      "--no-entry", "--gc-sections", "--max-memory=2097152",
      ...allocExports.map(name => `--export=${name}`),
      join(buildDir, "libkeel_rt_micro_wasm32.a"),
      "-o", wasmPath,
    ], work)
    const {exports} = await WebAssembly.instantiate(await loadModule(wasmPath))
    verifyAlignedAlloc(exports, {wasm64: false})
  })
  await t.test("wasm64 aligned allocator ABI validation and overflow bounds", async t => {
    const archive = join(buildDir, "libkeel_rt_micro_wasm64.a")
    if (!existsSync(archive)) {
      t.skip("libkeel_rt_micro_wasm64.a is not present in build directory")
      return
    }
    if (!WebAssembly.validate(wasm64Probe())) {
      t.skip("memory64 is not supported by this Node runtime")
      return
    }
    const wasmPath = join(work, "allocator-wasm64.wasm")
    const allocExports = ["keel_wasm_aligned_alloc", "malloc", "calloc", "realloc", "free"]
    run(linker, [
      "--no-entry", "--gc-sections", "-mwasm64", "--max-memory=2097152",
      ...allocExports.map(name => `--export=${name}`),
      archive,
      "-o", wasmPath,
    ], work)
    const {exports} = await WebAssembly.instantiate(await loadModule(wasmPath))
    verifyAlignedAlloc(exports, {wasm64: true})
  })

  const stage0 = process.argv[3] ? resolve(process.argv[3]) : undefined
  const stage1 = resolve(process.env.KOVA ?? join(buildDir, "kova" + suffix))
  const compilers = [[stage1, "Stage-1"]]
  if (stage0) compilers.unshift([stage0, "Stage-0"])
  for (const [compiler, label] of compilers) {
    const isStage1 = label === "Stage-1"
    await t.test(`${label} native f64 math instructions`, async () => {
      const targets = [wasmTarget, wasiTarget]
      if (existsSync(join(buildDir, "libkeel_rt_micro_wasm64.a")) && WebAssembly.validate(wasm64Probe()))
        targets.push("wasm64-unknown-unknown")
      await verifyNativeMath(work, compiler, targets, objdump, isStage1)
    })
    await t.test(`${label} linked math FFI stays on the linker path`, async () => {
      await verifyLinkedMath(work, compiler, clang, objdump, wasmFlags, isStage1)
    })
    await t.test(`${label} math, rand and time on native and WASIp2`, async () => {
      const fixtures = await mkdtemp(join(work, "fixtures-"))
      // Only frozen Stage-0 inputs retain legacy fallback and early-return syntax.
      await writeFile(join(fixtures, "pure.kova"), isStage1 ? pureFixture
        : pureFixture.replace("items.get(0) ?? 0", "items.get(0) orelse 0")
          .replace("FloatMath, total_cmp_f64", "sin, sqrt, pow, total_cmp_f64")
          .replace("(81.0).sqrt()", "unsafe { sqrt(81.0) }")
          .replace("(0.0).sin()", "unsafe { sin(0.0) }")
          .replace("(2.0).pow(10.0)", "unsafe { pow(2.0, 10.0) }"))
      await writeFile(join(fixtures, "services.kova"), isStage1 ? servicesFixture
        : servicesFixture.replace(
          "let Some(future) = instant.checked_add_ns(3000000000) else { return 1 }",
          "let future = instant.checked_add_ns(3000000000) orelse { return 1 }"))
      await verifyFixture(fixtures, compiler, "pure", [])
      const state = await verifyFixture(fixtures, compiler, "services", [monotonicImport, wallImport, randomImport])
      assert.deepEqual(state.lengths, [10, 10, 8])
    })
  }
  await t.test("Stage-1 ChaCha8 drains its final block before trapping", async () => {
    const source = join(work, "chacha8-exhaustion.kova")
    const rand = await readFile(join(root, "std/rand/rand.kova"), "utf8")
    const chacha = rand.indexOf("\nstruct ChaChaLane {")
    assert.ok(chacha >= 0, "ChaCha8 implementation is present in std.rand")
    // Compile the generator beside the test so it can seed the private counter.
    await writeFile(source, "import std.err.{isolate}\n" + rand.slice(chacha) + `
@test("ChaCha8 exhausts its 64-bit block counter")
fn chacha8_exhaustion() {
    let mut rng = ChaCha8.from_seed(0, 0, 0, 0, 0, 0, 0, 0)
    rng.counter = 0xffffffffffffffff
    let expected: [8]u64 = [
        0x11bb2fcace0b8adf, 0x0744a6a98f97291f, 0x245af55f97ed8cc6, 0xef6a7e68d0657270,
        0xa7b0e446ac7e59b3, 0x5a77f1b0c8493a9b, 0xcb9b6d6aebd7edc3, 0x14e0797a5176f238,
    ]
    for i in 0..8 {
        assert_msg(rng.next_u64() == expected[i], "ChaCha8 final block word")
    }
    let drained = rng
    let result = isolate(|| -> u32 {
        let mut exhausted = drained
        return exhausted.next_u32()
    })
    match result {
        Ok(_) => assert_msg(false, "ChaCha8 reused the keystream after its final block"),
        Err(trap) => assert_eq(trap.message, "ChaCha8 block counter exhausted"),
    }
}
`)
    run(stage1, ["test", source], work)
  })
  await t.test("Stage-1 UUID and ULID on native and WASIp2", async () => {
    const fixtures = await mkdtemp(join(work, "fixtures-"))
    await writeFile(join(fixtures, "uuid.kova"), uuidFixture)
    await writeFile(join(fixtures, "uuid-services.kova"), uuidServicesFixture)
    await verifyFixture(fixtures, stage1, "uuid", [])
    const state = await verifyFixture(fixtures, stage1, "uuid-services", [wallImport, randomImport])
    assert.deepEqual(state.lengths, [8, 8, 8, 8, 10])
  })
  if (stage0) {
    await t.test("Stage-0 reports its tuple syntax limitation in std.uuid", async () => {
      const source = join(work, "uuid-stage0.kova")
      await writeFile(source, "import std.uuid.{Uuid}\nfn main() -> i64 { return Uuid.nil().version() }\n")
      const {stderr} = run(stage0, ["check", source], work, "failure")
      assert.match(stderr, /error\[E0101\]: expected `\)`, found `,`/)
      assert.match(stderr, /pub fn v4_with_rng\(mut rng: Rng\) -> \(Uuid, Rng\)/)
    })
  }
})
