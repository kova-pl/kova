import {createHash} from "node:crypto"
import {watch} from "node:fs"
import {readFile, rename, writeFile} from "node:fs/promises"
import {dirname, join} from "node:path"

const [entry, output] = process.argv.slice(2)
const sourceDir = dirname(entry)
const entrySource = await readFile(entry, "utf8")
const modules = [...entrySource.matchAll(/^import \{(card\d{3})\} from "\.\/(p\d{3}\.mjs)"$/gm)]
const exportLine = "export const views = [" + modules.map(([, name]) => name).join(", ") + "]"
if (!modules.length || entrySource !== modules.map(([line]) => line).join("\n") + "\n" + exportLine + "\n") {
  throw new Error("Invalid generated package entry")
}

const notify = event => console.log(JSON.stringify(event))
let previous = ""
let generation = 0
async function rebundle() {
  const inputs = await Promise.all(modules.map(async ([, name, file]) => {
    const source = await readFile(join(sourceDir, file), "utf8")
    if (!source.startsWith("export const " + name + " = ")) throw new Error("Invalid module " + file)
    return source.slice("export ".length)
  }))
  const bundle = inputs.join("") + exportLine + "\n"
  const sha256 = createHash("sha256").update(bundle).digest("hex")
  if (sha256 === previous) return
  await writeFile(output + ".next", bundle)
  await rename(output + ".next", output)
  notify({event: previous ? "hmr_patch" : "hmr_ready", generation, sha256})
  previous = sha256
  generation++
}

let changed = false
let running = false
async function onSave() {
  changed = true
  if (running) return
  running = true
  try {
    while (changed) {
      changed = false
      await rebundle()
    }
  } catch (error) {
    console.error(error)
    watcher.close()
    process.exitCode = 1
  } finally {
    running = false
  }
}

const watcher = watch(sourceDir, (_, filename) => {
  if (!filename || /^p\d{3}\.mjs$/.test(filename)) void onSave()
})
try {
  await rebundle()
} catch (error) {
  watcher.close()
  throw error
}
