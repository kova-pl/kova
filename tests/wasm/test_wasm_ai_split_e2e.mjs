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
const compilers = inputs.length ? inputs : [`build/wave-int-rfc6-rfc7/kova${process.platform === "win32" ? ".exe" : ""}`]
const target = "--target=wasm32-unknown-unknown"
const loaderFiles = ["keel-loader.mjs", "keel-wasm-host.mjs"]

function transferSizes(files) {
  return {
    raw: files.reduce((total, bytes) => total + bytes.length, 0),
    gzip: files.reduce((total, bytes) => total + gzipSync(bytes).length, 0),
  }
}

for (const input of compilers) {
  const compiler = resolve(input)
  test(`${basename(compiler)} applies a live split with first-load savings and guards tiny modules`, async t => {
    const work = await mkdtemp(join(tmpdir(), "keel-ai-split-"))
    t.after(() => rm(work, {recursive: true, force: true}))
    const cli = (args, expected = 0, cache = "profile") => {
      const result = spawnSync(compiler, args, {cwd: work, encoding: "utf8", env: {...process.env,
        KEEL_GLOBAL_CACHE_DIR: join(work, cache, "cas"), KEEL_LOCAL_CACHE_DIR: join(work, cache, "local")}})
      assert.ifError(result.error)
      assert.equal(result.status, expected, `${args.join(" ")}\n${result.stdout}${result.stderr}`)
      return result.stdout
    }
    const json = async path => JSON.parse(await readFile(join(work, path), "utf8"))
    const artifact = path => readFile(join(work, path))
    const build = ["build", "main.kova", target, "-Oz"]
    const setPhase = (memory, phase) => new DataView(memory.buffer).setBigInt64(32, phase, true)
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
    await writeFile(join(work, "main.kova"), source)
    await writeFile(join(work, "editor.kova"), `package editor
@inline(never)
pub fn edit_score() -> i64 { return 7 }
`)
    // A runtime-selected palette table models export data that stays cold during the trace.
    // Fixed xorshift32 values keep the data substantial under -Oz and gzip on both frontends.
    let seed = 0x83d2e4b1
    const values = Array.from({length: 4096}, () => {
      seed ^= seed << 13
      seed ^= seed >>> 17
      seed ^= seed << 5
      return seed >>> 0
    })
    const writeExporter = values => writeFile(join(work, "exporter.kova"), `package exporter
@inline(never)
pub fn export_score(index: i64) -> i64 {
    let palette: [${values.length}]i64 = [${values.join(", ")}]
    return palette[index]
}
`)
    await writeExporter(values)

    const phases = [0n, 1n, 139n]
    cli([...build, "-o", "standalone.wasm"])
    const standalone = await artifact("standalone.wasm")
    const before = transferSizes([standalone])
    const {instance: {exports: baseline}} = await WebAssembly.instantiate(standalone)
    const scores = phases.map(phase => {
      setPhase(baseline.memory, phase)
      return baseline.keel_fn_main()
    })
    assert.deepEqual(scores, [42n, 7n, BigInt(values[137])])

    async function analyze(name) {
      const trace = `${name}.wasm`
      const symbolsPath = `${trace}.symbols.json`
      cli([...build, "--wasm-trace", "-o", trace])
      const symbols = await json(symbolsPath)
      assert.equal(symbols.target, target.slice(9))
      assert.deepEqual(symbols.functions.map(fn => fn.fn_id), symbols.functions.map((_, i) => i))
      const recorder = createTraceRecorder({symbols, now: () => 100})
      const {instance: {exports}} = await WebAssembly.instantiate(await artifact(trace), recorder.imports())
      assert.equal(exports.keel_fn_main(), 42n)
      recorder.markPhase("open_editor")
      recorder.markPhase("boot")
      setPhase(exports.memory, 1n)
      assert.equal(exports.keel_fn_main(), 7n)
      assert.equal(exports.keel_wasm_trace_overflowed(), 0)
      await writeFile(join(work, `${name}.json`), recorder.exportTrace())
      const report = JSON.parse(cli(["wasm", "analyze-trace", `${name}.json`, "--symbols", symbolsPath,
        "--plan-out", `${name}-plan.json`]))
      return {symbols, report}
    }

    const {symbols, report} = await analyze("trace")
    assert.equal(report.validation.ok, true)
    assert.equal(report.net_savings_positive, true, JSON.stringify(report.validation))
    assert.equal(report.recommendation, "split")
    assert.ok(report.estimated_first_load_delta_bytes < 0)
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
    const plan = await json("trace-plan.json")
    assert.deepEqual(plan.lazy_packages, ["editor", "exporter"])
    plan.prefetch_hints.open_editor = ["editor"]
    const invalid = {...plan, lazy_packages: [...plan.lazy_packages, "std_core"]}
    await writeFile(join(work, "invalid-plan.json"), JSON.stringify(invalid))
    const rejected = JSON.parse(cli(["build", "main.kova", target, "--wasm-chunks=layered",
      "--wasm-split-plan=invalid-plan.json", "--apply-plan"], 1))
    assert.ok(!rejected.ok && rejected.errors.some(error => error.code === "E_SPLIT_IMMUTABLE"))
    await writeFile(join(work, "trace-plan.json"), JSON.stringify(plan))

    const layered = [...build, "--wasm-chunks=layered"]
    const args = [...layered, "--wasm-split-plan=trace-plan.json", "-o", "split"]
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
    await writeFile(join(work, "main.kova"), scopedSource)
    cli(["check", "main.kova", target])
    const bundled = join(work, "trace-plan.json.symbols.json")
    await writeFile(bundled, JSON.stringify({...symbols, source_hashes: {}}))
    for (const flags of [[], ["--apply-plan"], ["--apply-plan", "--dry-run"]]) {
      const rejected = JSON.parse(cli([...args, ...flags], 1))
      assert.ok(!rejected.ok && rejected.edits.length === 2)
      assert.ok(rejected.edits.every(edit => !edit.applied && edit.blocked_reason.startsWith("E0920:")),
        JSON.stringify(rejected))
      assert.equal(await readFile(join(work, "main.kova"), "utf8"), scopedSource)
    }
    await rm(bundled)
    await writeFile(join(work, "main.kova"), source)

    const preview = JSON.parse(cli([...args, "--apply-plan", "--dry-run"]))
    assert.ok(preview.ok && preview.dry_run)
    assert.equal(preview.estimated_first_load_delta_bytes, report.estimated_first_load_delta_bytes)
    assert.equal(preview.edits.length, 2)
    assert.ok(preview.edits.every(edit => !edit.applied))
    assert.equal(await readFile(join(work, "main.kova"), "utf8"), source)
    const grouped = {...plan, package_groups: {document_tools: ["editor", "exporter"]}}
    await writeFile(join(work, "trace-plan.json"), JSON.stringify(grouped))
    assert.ok(JSON.parse(cli(args)).ok)
    const groupedMap = await json("split/importmap.json")
    const prefetched = groupedMap.prefetch.open_editor.filter(id => !groupedMap.preload[groupedMap.entry].includes(id))
    assert.deepEqual(prefetched.map(id => id.split("@")[0]), ["keel:editor", "keel:exporter"])
    assert.equal(await readFile(join(work, "main.kova"), "utf8"), source)
    await writeFile(join(work, "trace-plan.json"), JSON.stringify(plan))
    const [edits, size] = cli([...args, "--apply-plan"], 0, "deployment").trim().split("\n").map(JSON.parse)
    assert.ok(edits.ok && edits.edits.every(edit => edit.applied))
    assert.match(await readFile(join(work, "main.kova"), "utf8"), /lazy import editor.*\nlazy import exporter/)
    assert.ok(size.before_first_load_bytes > size.after_first_load_bytes, JSON.stringify(size))
    assert.equal(size.net_savings_positive, true)

    // Rebuild from the edited source so the test also exercises each compiler's
    // normal layered build path. Stage-0 delegates plan application to Stage-1.
    cli([...layered, "-o", "rebuilt"], 0, "deployment")
    for (const directory of ["split", "rebuilt"]) {
      const map = await json(join(directory, "importmap.json"))
      const id = pkg => Object.keys(map.imports).find(id => id.startsWith(`keel:${pkg}@`))
      const read = url => artifact(join(directory, url))
      const entryFiles = [map.entry, ...map.preload[map.entry]].map(key => map.imports[key])
      const editorChunk = map.imports[id("editor")]
      const exportChunk = map.imports[id("exporter")]
      const baseFiles = ["keel_rt_core", "std_core"].map(pkg => map.imports[id(pkg)])
      assert.ok(editorChunk.startsWith("chunk_editor.") && exportChunk.startsWith("chunk_exporter."))
      const firstLoad = await Promise.all(entryFiles.map(read))
      const loaderJs = await Promise.all(loaderFiles.map(read))
      const cold = transferSizes([...firstLoad, ...loaderJs])
      // A repeat visitor can reuse the loader and the content-addressed base while fetching a new app.
      const warm = transferSizes(firstLoad.filter((_, i) => !baseFiles.includes(entryFiles[i])))
      for (const [cache, after] of [["cold", cold], ["warm", warm]]) {
        assert.ok(after.raw < before.raw && after.gzip < before.gzip,
          `${directory} ${cache} first load ${JSON.stringify(before)} → ${JSON.stringify(after)}`)
      }
      if (directory === "split") assert.equal(size.after_first_load_bytes, transferSizes(firstLoad).raw)
      const l0 = transferSizes(await Promise.all(baseFiles.map(read))).gzip
      assert.ok(l0 <= 8192, `L0 runtime and std_core weigh ${l0} bytes gzip`)

      const urls = []
      const {createLoader} = await import(pathToFileURL(join(work, directory, "keel-loader.mjs")))
      const loader = await createLoader(map, {fetch: async url => {
        urls.push(url)
        return new Response(await read(url), {headers: {"Content-Type": "application/wasm"}})
      }})
      assert.equal(await loader.run(), scores[0])
      assert.deepEqual(new Set(urls), new Set(entryFiles))
      assert.ok(!urls.includes(editorChunk) && !urls.includes(exportChunk))
      if (directory === "split") {
        assert.ok(map.prefetch.open_editor.includes(id("editor")))
        await loader.prefetch("open_editor")
        assert.ok(urls.includes(editorChunk))
      }
      setPhase(loader.memory, phases[1])
      assert.equal(await loader.run(), scores[1])
      assert.ok(urls.includes(editorChunk) && !urls.includes(exportChunk))
      setPhase(loader.memory, phases[2])
      assert.equal(await loader.run(), scores[2])
      assert.equal(urls.filter(url => url === exportChunk).length, 1)
      const loaded = urls.length
      assert.equal(await loader.run(), scores[2])
      assert.equal(urls.length, loaded, "repeat export fetches no more chunks")
      t.diagnostic(`${directory} first-load raw/gzip bytes ${before.raw}/${before.gzip} → ` +
        `${cold.raw}/${cold.gzip} cold, ${warm.raw}/${warm.gzip} warm`)
    }

    await writeFile(join(work, "main.kova"), source)
    await writeExporter([19, 23, 29, 31])
    const {report: tiny} = await analyze("tiny")
    assert.ok(tiny.validation.ok && tiny.validation.errors.length === 0)
    assert.deepEqual(tiny.recommended_plan.lazy_packages, ["editor", "exporter"])
    assert.ok(tiny.estimated_cold_deferred_bytes > 0)
    assert.ok(tiny.estimated_cold_deferred_bytes < tiny.estimated_layered_overhead_gzip_bytes)
    assert.ok(tiny.estimated_first_load_delta_bytes > 0)
    assert.equal(tiny.net_savings_positive, false)
    assert.equal(tiny.recommendation, "keep_standalone")
    const tinyPreview = JSON.parse(cli([...layered, "--wasm-split-plan=tiny-plan.json", "--apply-plan", "--dry-run"]))
    assert.ok(tinyPreview.ok && tinyPreview.dry_run && tinyPreview.warnings.length > 0)
    assert.equal(tinyPreview.net_savings_positive, false)
    assert.equal(tinyPreview.recommendation, "keep_standalone")
    assert.equal(tinyPreview.estimated_first_load_delta_bytes, tiny.estimated_first_load_delta_bytes)
    assert.equal(await readFile(join(work, "main.kova"), "utf8"), source)
    t.diagnostic(`tiny fixture estimated first-load gzip regression +${tiny.estimated_first_load_delta_bytes} B`)
  })
}
