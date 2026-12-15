import {createReadStream} from "node:fs"
import {realpath, stat} from "node:fs/promises"
import {createServer} from "node:http"
import {extname, isAbsolute, relative, resolve, sep} from "node:path"
import {pipeline} from "node:stream/promises"
import {fileURLToPath} from "node:url"

const index = fileURLToPath(new URL("./index.html", import.meta.url))
const recorder = fileURLToPath(new URL("../../runtime/wasm/loader/keel-trace-recorder.mjs", import.meta.url))
const dist = await realpath(resolve(process.argv[2] ?? "dist"))
const types = new Map([
  [".html", "text/html; charset=utf-8"],
  [".mjs", "text/javascript; charset=utf-8"],
  [".json", "application/json"],
  [".wasm", "application/wasm"],
])

function fail(response, status, text) {
  response.writeHead(status, {"Content-Type": "text/plain; charset=utf-8"})
  response.end(text)
}

async function locate(path) {
  if (path === "/" || path === "/index.html") return index
  if (path === "/runtime/wasm/loader/keel-trace-recorder.mjs") return recorder
  if (!path.startsWith("/dist/")) return
  const file = await realpath(resolve(dist, path.slice("/dist/".length)))
  const within = relative(dist, file)
  if (within && within !== ".." && !within.startsWith(".." + sep) && !isAbsolute(within)) return file
}

const server = createServer(async (request, response) => {
  if (request.method !== "GET" && request.method !== "HEAD") {
    response.setHeader("Allow", "GET, HEAD")
    return fail(response, 405, "Method not allowed")
  }

  let path
  try {
    path = decodeURIComponent(new URL(request.url, "http://localhost").pathname)
  } catch {
    return fail(response, 400, "Invalid path")
  }

  try {
    const file = await locate(path)
    const type = file && types.get(extname(file))
    const info = type && await stat(file)
    if (!info || !info.isFile()) return fail(response, 404, "File not found")
    response.writeHead(200, {
      "Content-Type": type,
      "Content-Length": info.size,
      "Cache-Control": "no-store",
    })
    if (request.method === "HEAD") return response.end()
    await pipeline(createReadStream(file), response)
  } catch (error) {
    if (response.headersSent) return response.destroy(error)
    if (error.code === "ENOENT" || error.code === "ENOTDIR") return fail(response, 404, "File not found")
    console.error(error.message)
    return fail(response, 500, "Could not read file")
  }
})

server.listen(Number(process.env.PORT ?? 4173), "127.0.0.1", () => {
  console.log(`Keel WASM split demo at http://127.0.0.1:${server.address().port}/`)
})
