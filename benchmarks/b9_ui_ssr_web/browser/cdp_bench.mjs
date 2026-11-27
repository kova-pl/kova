import assert from "node:assert/strict"
import {spawn} from "node:child_process"
import {mkdir, readFile} from "node:fs/promises"
import {createServer} from "node:http"
import {once} from "node:events"
import {join} from "node:path"
import {setTimeout as delay} from "node:timers/promises"
import {gzipSync} from "node:zlib"

const [chrome, profileDir, tablePath, loaderPath, wasmPath, roundsArg, warmupArg, rowsArg] =
  process.argv.slice(2)
const rounds = Number(roundsArg), warmup = Number(warmupArg), rows = Number(rowsArg)
const here = name => new URL(name, import.meta.url)
const deadlineMs = 10_000

async function eventually(attempt, description) {
  const deadline = performance.now() + deadlineMs
  while (performance.now() < deadline) {
    const result = await attempt()
    if (result) return result
    await delay(20)
  }
  throw new Error("Timed out waiting for " + description)
}

async function connect(url, errors) {
  const socket = new WebSocket(url)
  const pending = new Map()
  let sequence = 0
  socket.addEventListener("message", ({data}) => {
    const {id, method, params, result, error} = JSON.parse(data)
    if (id) {
      const request = pending.get(id)
      if (!request) return
      pending.delete(id)
      clearTimeout(request.timer)
      if (error) request.reject(new Error(request.method + " " + JSON.stringify(error)))
      else request.resolve(result)
    } else if (method === "Runtime.exceptionThrown" ||
               method === "Runtime.consoleAPICalled" && ["error", "assert"].includes(params.type) ||
               method === "Log.entryAdded" && params.entry.level === "error") {
      errors.push({method, params})
    }
  })
  try {
    await once(socket, "open", {signal: AbortSignal.timeout(deadlineMs)})
  } catch (error) {
    socket.close()
    throw new Error("Could not open Chrome CDP WebSocket", {cause: error})
  }
  const send = (method, params = {}) => new Promise((resolve, reject) => {
    const id = ++sequence
    const timer = setTimeout(() => {
      pending.delete(id)
      reject(new Error("CDP command timed out " + method))
    }, deadlineMs)
    pending.set(id, {method, timer, resolve, reject})
    socket.send(JSON.stringify({id, method, params}))
  })
  socket.addEventListener("close", () => {
    for (const request of pending.values()) {
      clearTimeout(request.timer)
      request.reject(new Error("CDP closed during " + request.method))
    }
    pending.clear()
  })
  const evaluate = async expression => {
    const {result, exceptionDetails} = await send("Runtime.evaluate", {
      expression, returnByValue: true, awaitPromise: true,
    })
    if (exceptionDetails) throw new Error(result.description ?? exceptionDetails.text)
    return result.value
  }
  return {socket, send, evaluate}
}

const files = await Promise.all([
  readFile(tablePath, "utf8"), readFile(here("page_resume.html"), "utf8"),
  readFile(here("page_rehydrate.html"), "utf8"), readFile(here("page.mjs")),
  readFile(loaderPath), readFile(wasmPath),
])
const [table, resume, rehydrate, pageJS, loader, wasm] = files
const routes = new Map()
function route(path, type, body) {
  routes.set(path, {type, bytes: gzipSync(body)})
}
for (const [profile, html] of [["resume", resume], ["rehydrate", rehydrate]]) {
  assert.equal(html.split("<!--BENCH_TABLE-->").length, 2)
  route("/" + profile, "text/html; charset=utf-8", html.replace("<!--BENCH_TABLE-->", () => table))
}
route("/page.mjs", "text/javascript; charset=utf-8", pageJS)
route("/keel-ui-resume.mjs", "text/javascript; charset=utf-8", loader)
route("/handler.wasm", "application/wasm", wasm)
const server = createServer((request, response) => {
  const path = new URL(request.url, "http://localhost").pathname
  const entry = routes.get(path)
  if (!entry) {
    response.writeHead(path === "/favicon.ico" ? 204 : 404).end()
    return
  }
  response.writeHead(200, {"Content-Type": entry.type, "Content-Encoding": "gzip",
    "Content-Length": entry.bytes.length, "Cache-Control": "no-store"})
  response.end(entry.bytes)
})
server.listen(0, "127.0.0.1")
await once(server, "listening")
const origin = "http://127.0.0.1:" + server.address().port
const crashDumpsDir = join(profileDir, "crash-dumps")
await mkdir(crashDumpsDir, {recursive: true})
const browser = spawn(chrome, ["--headless=new", "--remote-debugging-port=0",
  "--user-data-dir=" + profileDir, "--crash-dumps-dir=" + crashDumpsDir,
  "--no-first-run", "--no-default-browser-check",
  "--disable-background-networking", "--disable-component-update", "--disable-extensions", "about:blank"],
{stdio: ["ignore", "ignore", "pipe"], detached: true})
let chromeLog = ""
let chromeError
browser.once("error", error => { chromeError = error })
browser.stderr.setEncoding("utf8").on("data", chunk => { chromeLog = (chromeLog + chunk).slice(-8192) })
const errors = []
let cdp

function chromeGone() {
  return browser.exitCode !== null || browser.signalCode !== null
}

function chromeGroupAlive() {
  if (browser.pid === undefined) return false
  if (process.platform === "win32") return !chromeGone()
  try {
    process.kill(-browser.pid, 0)
    return true
  } catch (error) {
    return error.code !== "ESRCH"
  }
}

function signalChrome(signal) {
  if (browser.pid === undefined) return
  try {
    if (process.platform === "win32") browser.kill(signal)
    else process.kill(-browser.pid, signal)
  } catch (error) {
    if (error.code !== "ESRCH") throw error
  }
}

async function waitForChromeGroup(limitMs) {
  const deadline = performance.now() + limitMs
  while (performance.now() < deadline) {
    if (!chromeGroupAlive()) return true
    await delay(20)
  }
  return !chromeGroupAlive()
}

async function terminateChrome() {
  try {
    if (cdp && !chromeGone()) {
      await Promise.race([
        cdp.send("Browser.close", {}, 1000).catch(() => {}),
        delay(1000),
      ])
    }
  } finally {
    cdp?.socket.close()
    if (!(await waitForChromeGroup(250))) {
      signalChrome("SIGTERM")
      if (!(await waitForChromeGroup(1000))) {
        signalChrome("SIGKILL")
        await waitForChromeGroup(500)
      }
    }
    browser.stderr.destroy()
    browser.unref()
  }
}

try {
  const port = await eventually(async () => {
    if (chromeError) throw chromeError
    if (browser.exitCode !== null) throw new Error("Chrome exited early")
    try {
      const info = await readFile(join(profileDir, "DevToolsActivePort"), "utf8")
      return /^\d+$/.test(info.split("\n")[0]) && info.split("\n")[0]
    } catch (error) {
      if (error.code !== "ENOENT") throw error
    }
  }, "Chrome DevTools port")
  const response = await fetch("http://127.0.0.1:" + port + "/json/list", {
    signal: AbortSignal.timeout(deadlineMs),
  })
  const targets = await response.json()
  const tab = targets.find(target => target.type === "page")
  assert.ok(tab?.webSocketDebuggerUrl, "Chrome page has no CDP WebSocket")
  cdp = await connect(tab.webSocketDebuggerUrl, errors)
  const {send, evaluate} = cdp
  await send("Runtime.enable")
  await send("Log.enable")
  await send("Page.enable")
  await send("Network.enable")
  await send("Network.setCacheDisabled", {cacheDisabled: true})
  await send("Emulation.setDeviceMetricsOverride", {width: 1280, height: 800, deviceScaleFactor: 1, mobile: false})

  const results = {resume: [], rehydrate: []}
  let checksum
  for (let round = -warmup; round < rounds; round++) {
    const profiles = ["resume", "rehydrate"]
    if ((round + warmup) % 2) profiles.reverse()
    for (const profile of profiles) {
      const url = origin + "/" + profile + "?round=" + round
      const navigation = await send("Page.navigate", {url})
      assert.equal(navigation.errorText, undefined)
      const point = await eventually(async () => {
        try {
          return await evaluate(`location.href === ${JSON.stringify(url)} && window.bench && (() => {
            const {x, y, width, height} = document.querySelector("#first-click").getBoundingClientRect()
            return {x: x + width / 2, y: y + height / 2}
          })()`)
        } catch (error) {
          if (!/context|navigat/i.test(error.message)) throw error
        }
      }, profile + " boot")
      await send("Input.dispatchMouseEvent", {...point, type: "mousePressed", button: "left", clickCount: 1})
      await send("Input.dispatchMouseEvent", {...point, type: "mouseReleased", button: "left", clickCount: 1})
      await eventually(() => evaluate("window.bench.click.value === 42"), profile + " first click")
      const cold = await evaluate("window.bench.coldMetrics()")
      const dom = await evaluate(`window.bench.domBench(${rows})`)
      checksum ??= dom.checksums
      assert.deepEqual(dom.checksums, checksum, "browser DOM checksums differ")
      assert.equal(cold.resume_gzip_bytes, profile === "resume" ? routes.get("/keel-ui-resume.mjs").bytes.length : 0)
      assert.deepEqual(errors, [], "Chrome console or runtime errors")
      if (round >= 0) results[profile].push({...cold, ...dom.timings})
    }
  }
  console.log(JSON.stringify({results, checksums: checksum, console_errors: errors.length}))
} catch (error) {
  throw new Error("Chrome benchmark failed\n" + chromeLog + "\n" + JSON.stringify(errors), {cause: error})
} finally {
  await terminateChrome()
  server.closeAllConnections()
  await new Promise(resolve => server.close(resolve))
}
