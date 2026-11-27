import assert from "node:assert/strict"
import {spawnSync} from "node:child_process"
import {mkdtemp, readFile, rm, writeFile} from "node:fs/promises"
import {tmpdir} from "node:os"
import {basename, join, resolve} from "node:path"
import test from "node:test"
import {pathToFileURL} from "node:url"
import {gzipSync} from "node:zlib"

import {createTraceRecorder} from "../../std/wasm/loader/keel-trace-recorder.mjs"

const inputs = process.argv.slice(2)
const compilers = inputs.length ? inputs : ["build/wave-int-rfc6-rfc7/keelc"]
const target = "--target=wasm32-unknown-unknown"

for (const input of compilers) {
  const compiler = resolve(input)
  test(`${basename(compiler)} traces interactions and applies a live split`, async t => {
    const work = await mkdtemp(join(tmpdir(), "keel-ai-split-"))
    t.after(() => rm(work, {recursive: true, force: true}))
    const cli = (args, expected = 0) => {
      const result = spawnSync(compiler, args, {cwd: work, encoding: "utf8", env: {...process.env,
        KEEL_GLOBAL_CACHE_DIR: join(work, "cas"), KEEL_LOCAL_CACHE_DIR: join(work, "local")}})
      assert.ifError(result.error)
      assert.equal(result.status, expected, `${args.join(" ")}\n${result.stdout}${result.stderr}`)
      return result.stdout
    }
    const json = async path => JSON.parse(await readFile(join(work, path), "utf8"))
    const wasm = path => readFile(join(work, path))
    const source = `package app
import editor.{edit_score}
import exporter.{export_score}
fn main() -> i64 {
    let phase = unsafe { ptr_load[i64](32, 0) }
    if phase == 1 { return open_editor() }
    if phase > 1 { return export_score(phase - 2) }
    return 42
}
@inline(never)
fn open_editor() -> i64 { return edit_score() }
`
    await writeFile(join(work, "main.keel"), source)
    await writeFile(join(work, "editor.keel"), `package editor
@inline(never)
pub fn edit_score() -> i64 { return 7 }
`)
    // The export branch is reachable but stays cold through the captured interactions.
    const values = Array.from({length: 2048}, (_, i) => Math.imul(i + 1, 0x9e3779b9) >>> 0)
    await writeFile(join(work, "exporter.keel"), `package exporter
@inline(never)
pub fn export_score(index: i64) -> i64 {
    let colors: [${values.length}]i64 = [${values.join(", ")}]
    return colors[index]
}
`)

    cli(["build", "main.keel", target, "-Oz", "--wasm-trace", "-o", join(work, "trace.wasm")])
    const symbols = await json("trace.wasm.symbols.json")
    assert.equal(symbols.target, target.slice(9))
    assert.deepEqual(symbols.functions.map(fn => fn.fn_id), symbols.functions.map((_, i) => i))
    const recorder = createTraceRecorder({symbols, now: () => 100})
    const {instance: {exports}} = await WebAssembly.instantiate(await wasm("trace.wasm"), recorder.imports())
    assert.equal(exports.keel_fn_main(), 42n)
    recorder.markPhase("open_editor")
    recorder.markPhase("boot")
    new DataView(exports.memory.buffer).setBigInt64(32, 1n, true)
    assert.equal(exports.keel_fn_main(), 7n)
    assert.equal(exports.keel_wasm_trace_overflowed(), 0)
    await writeFile(join(work, "keel-wasm-trace.json"), recorder.exportTrace())

    cli(["wasm", "analyze-trace", "keel-wasm-trace.json", "--symbols", "trace.wasm.symbols.json",
      "--out", join(work, "wasm-profile-report.json"), "--plan-out", join(work, "wasm-split-plan.json")])
    const report = await json("wasm-profile-report.json")
    const packages = Object.fromEntries(report.packages.map(p => [p.symbol.name, p]))
    assert.equal(packages.app.classification, "boot_hot")
    assert.equal(packages.editor.classification, "deferred_by_phase")
    assert.equal(packages.editor.phase, "boot")
    assert.ok(Object.hasOwn(report.deferred_by_phase, "boot"))
    assert.equal(packages.exporter.classification, "cold_never_called")
    const editor = report.functions.find(fn => fn.symbol.package === "editor")
    assert.equal(editor.classification, "deferred_by_phase")
    assert.equal(editor.first_touch.phase_index, 2)
    assert.equal(symbols.functions[editor.first_touch.caller_fn_id].name, "open_editor")
    const plan = await json("wasm-split-plan.json")
    assert.deepEqual(plan.lazy_packages, ["editor", "exporter"])
    plan.prefetch_hints.open_editor = ["editor"]
    plan.package_groups.document_tools = ["editor", "exporter"]
    const invalid = {...plan, lazy_packages: [...plan.lazy_packages, "std_core"]}
    await writeFile(join(work, "invalid-plan.json"), JSON.stringify(invalid))
    const rejected = JSON.parse(cli(["build", "main.keel", target, "--wasm-chunks=layered",
      "--wasm-split-plan=invalid-plan.json", "--apply-plan"], 1))
    assert.ok(!rejected.ok && rejected.errors.some(error => error.code === "E_SPLIT_IMMUTABLE"))
    await writeFile(join(work, "wasm-split-plan.json"), JSON.stringify(plan))

    const args = ["build", "main.keel", target, "-Oz", "--wasm-chunks=layered",
      "--wasm-split-plan=wasm-split-plan.json", "-o", "split"]
    const scopedSource = `package app
import std.err.{ServiceErrMgr}
import editor.{edit_score}
import exporter.{export_score}
fn main() -> i64 {
    let mgr = ServiceErrMgr.create()
    defer mgr.destroy()
    with (err: mgr) {
        assert_eq(edit_score(), 7)
    }
    return 0
}
`
    await writeFile(join(work, "main.keel"), scopedSource)
    cli(["check", "main.keel", target])
    await writeFile(join(work, "wasm-split-plan.json.symbols.json"), JSON.stringify({...symbols, source_hashes: {}}))
    for (const flags of [[], ["--apply-plan"], ["--apply-plan", "--dry-run"]]) {
      const rejected = JSON.parse(cli([...args, ...flags], 1))
      assert.ok(!rejected.ok && rejected.edits.length === 2)
      assert.ok(rejected.edits.every(edit => !edit.applied && edit.blocked_reason.startsWith("E0920:")),
        JSON.stringify(rejected))
      assert.equal(await readFile(join(work, "main.keel"), "utf8"), scopedSource)
    }
    await rm(join(work, "wasm-split-plan.json.symbols.json"))
    await writeFile(join(work, "main.keel"), source)

    const preview = JSON.parse(cli([...args, "--apply-plan", "--dry-run"]))
    assert.ok(preview.ok && preview.dry_run)
    assert.equal(preview.edits.length, 2)
    assert.ok(preview.edits.every(edit => !edit.applied))
    assert.equal(await readFile(join(work, "main.keel"), "utf8"), source)
    assert.ok(JSON.parse(cli(args)).ok)
    assert.equal(await readFile(join(work, "main.keel"), "utf8"), source)
    const [edits, size] = cli([...args, "--apply-plan"]).split("\n").filter(Boolean).map(JSON.parse)
    assert.ok(edits.ok && edits.edits.every(edit => edit.applied))
    assert.match(await readFile(join(work, "main.keel"), "utf8"), /lazy import editor.*\nlazy import exporter/)
    assert.ok(size.before_first_load_bytes > size.after_first_load_bytes, JSON.stringify(size))

    const map = await json("split/importmap.json")
    const id = pkg => Object.keys(map.imports).find(id => id.startsWith(`keel:${pkg}@`))
    const started = [...new Set([map.entry, ...map.preload[map.entry]])]
    const firstLoad = await Promise.all(started.map(key => wasm(join("split", map.imports[key]))))
    assert.equal(size.after_first_load_bytes, firstLoad.reduce((sum, bytes) => sum + bytes.length, 0))
    const base = await Promise.all(["keel_rt_core", "std_core"].map(pkg => wasm(join("split", map.imports[id(pkg)]))))
    const l0 = base.reduce((sum, bytes) => sum + gzipSync(bytes).length, 0)
    assert.ok(l0 <= 8192, `L0 runtime and std_core weigh ${l0} bytes gzip`)
    assert.ok(map.imports[id("editor")].startsWith("chunk_editor."))
    assert.ok(!started.includes(id("editor")) && !started.includes(id("exporter")))
    assert.ok(map.prefetch.open_editor.includes(id("editor")))
    const urls = new Set()
    const {createLoader} = await import(pathToFileURL(join(work, "split/keel-loader.mjs")))
    const loader = await createLoader(map, {fetch: async url => {
      urls.add(url)
      return new Response(await wasm(join("split", url)), {headers: {"Content-Type": "application/wasm"}})
    }})
    assert.equal(await loader.run(), 42n)
    assert.ok(!urls.has(map.imports[id("editor")]))
    assert.ok(!urls.has(map.imports[id("exporter")]))
    await loader.prefetch("open_editor")
    assert.ok(urls.has(map.imports[id("editor")]) && urls.has(map.imports[id("exporter")]))
    new DataView(loader.memory.buffer).setBigInt64(32, 1n, true)
    assert.equal(await loader.run(), 7n)
    t.diagnostic(`first-load raw bytes ${size.before_first_load_bytes} → ${size.after_first_load_bytes}; L0 gzip ${l0}`)
  })
}
