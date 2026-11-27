const profile = document.documentElement.dataset.profile
const resume = profile === "resume"
const body = document.querySelector("tbody")
const root = document.querySelector("#app")
const button = document.querySelector("#first-click")
const result = document.querySelector("#handler-result")
const paint = () => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))
const label = id => id + " <script>&\"'"
const initial = Array.from(body.rows)
const comment = text => document.createComment(text)
const hexKey = id => String(id).replace(/\d/g, "3$&")
const expectedRows = 1000

function check(condition, message) {
  if (!condition) throw new Error(message)
}

function createRows(count) {
  const fragment = document.createDocumentFragment()
  for (let i = 0; i < count; i++) {
    const id = i + 1001
    const row = document.createElement("tr")
    const cell = document.createElement("td")
    cell.setAttribute("data-keel-node", "21")
    cell.setAttribute("aria-label", label(id))
    cell.append(comment("k:21"), document.createTextNode(label(id)), comment("/k:21"))
    row.append(comment("k:21"), cell, comment("/k:21"))
    fragment.append(comment("keel-row:" + hexKey(id)), row, comment("/keel-row"))
  }
  return fragment
}

function hydrateRows(rows) {
  const bindings = new Map()
  for (const [index, row] of rows.entries()) {
    const id = String(index + 1001)
    const cell = row.cells[0]
    check(row.childElementCount === 1 && row.cells.length === 1 && cell.tagName === "TD" &&
          cell.getAttribute("data-keel-node") === "21" &&
          cell.getAttribute("aria-label") === label(id), "SSR row structure")
    const children = Array.from(cell.childNodes)
    check(children.length === 3 && children[0].nodeType === Node.COMMENT_NODE &&
          children[0].data.trim() === "k:21" && children[1].nodeType === Node.TEXT_NODE &&
          children[1].nodeValue === label(id) && children[2].nodeType === Node.COMMENT_NODE &&
          children[2].data.trim() === "/k:21", "SSR cell structure")
    bindings.set(id, {row, cell, text: children[1]})
  }
  return bindings
}

function replaceRows(fragment) {
  body.replaceChildren(comment("k:10"), fragment, comment("/k:10"))
}

const click = {input_ms: null, handler_ms: null, value: null}
button.addEventListener("click", event => {
  check(event.isTrusted, "first interaction must come from Chrome input")
  click.input_ms = event.timeStamp
}, {once: true})

function handle(value) {
  click.handler_ms = performance.now()
  click.value = value
  result.textContent = value
}

let loader
let state
let hydratedRows
if (resume) {
  loader = await import("/keel-ui-resume.mjs")
  state = loader.resumeKeelRoot(root, {
    async loadChunk(chunk) {
      check(chunk === "handler", "unexpected resume chunk")
      try {
        const {instance} = await WebAssembly.instantiateStreaming(fetch("/handler.wasm"))
        return {handle: capture => handle(instance.exports.handle_click(capture))}
      } catch (error) {
        // The delegated loader catches dispatch failures. Report them to CDP.
        console.error(error)
        throw error
      }
    },
  })
} else {
  hydratedRows = hydrateRows(initial)
  check(hydratedRows.size === expectedRows, "SSR hydration row count")
  button.addEventListener("click", () => handle(21 * 2))
}
const readyMs = performance.now()
const sameRows = Array.from(body.rows)
  .filter((row, i) => row === initial[i]).length
check(initial.length === expectedRows && body.rows.length === expectedRows, "cold table row count")
check(sameRows === expectedRows, "boot row identity")
check(resume || initial.every((row, i) => {
  const binding = hydratedRows.get(String(i + 1001))
  return binding.row === row && binding.cell === body.rows[i].cells[0] &&
    binding.text === binding.cell.childNodes[1]
}), "hydrated node identity")
check(document.querySelector("#app script") === null && body.rows[0].cells[0].textContent === label(1001) &&
      body.rows[0].cells[0].getAttribute("aria-label") === label(1001), "escaped SSR payload")
await paint()
const tti = performance.now()

async function coldMetrics() {
  // PaintTiming entries may be delivered on a later frame.
  let fcp
  for (let i = 0; i < 60 && !fcp; i++) {
    fcp = performance.getEntriesByName("first-contentful-paint", "paint")[0]
    if (!fcp) await paint()
  }
  check(fcp && click.value === 42 && click.input_ms !== null && result.value === "42", "cold metrics")
  const navigation = performance.getEntriesByType("navigation")[0]
  const module = performance.getEntriesByName(location.origin + "/keel-ui-resume.mjs")[0]
  const wasm = performance.getEntriesByName(location.origin + "/handler.wasm")[0]
  check(resume ? module?.encodedBodySize > 0 && wasm?.encodedBodySize > 0 &&
        wasm.startTime >= click.input_ms : !module && !wasm,
        "handler or resume transfer missing")
  return {
    fcp_ms: fcp.startTime,
    tti_ms: tti,
    ready_ms: readyMs,
    first_click_ms: click.handler_ms - click.input_ms,
    html_to_first_handler_ms: click.handler_ms - navigation.domInteractive,
    navigation_transfer_bytes: navigation.transferSize,
    resume_gzip_bytes: module?.encodedBodySize ?? 0,
    resume_transfer_bytes: module?.transferSize ?? 0,
    wasm_transfer_bytes: wasm?.transferSize ?? 0,
    total_transfer_bytes: navigation.transferSize + performance.getEntriesByType("resource")
      .reduce((bytes, entry) => bytes + entry.transferSize, 0),
    preserved_rows: sameRows,
  }
}

function patch(ops) {
  loader.applyMountBatch(state, ops)
  if (state.lastError) throw state.lastError
}

async function domBench(count) {
  const timings = {}
  const checksums = {}
  const rows = () => Array.from(body.rows)
  const slot = 10
  const key = row => row.cells[0].getAttribute("aria-label").split(" ", 1)[0]
  const ids = Array.from({length: count}, (_, i) => i + 1001)
  const updated = new Set()
  let selected
  async function measure(operation, mutate, expected, expectedPatches) {
    const before = state?.trace.mountOps
    const start = performance.now()
    mutate()
    timings[operation + "_mutation_ms"] = performance.now() - start
    await paint()
    timings[operation + "_ms"] = performance.now() - start
    if (resume) check(state.trace.mountOps - before === expectedPatches, operation + " mount operations")
    const actual = rows().map(row => {
      const cell = row.cells[0]
      return [Number(key(row)), cell.textContent, cell.getAttribute("aria-label"), cell.className]
    })
    check(actual.length === expected.length && actual.every(([id, text, attr, css], index) =>
      id === expected[index] && text === label(id) + (updated.has(id) ? " !!!" : "") &&
      attr === label(id) && css === (id === selected ? "selected" : "")), operation + " DOM state")
    const digest = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(JSON.stringify(actual)))
    checksums[operation] = Array.from(new Uint8Array(digest), byte => byte.toString(16).padStart(2, "0")).join("")
  }
  if (resume) patch([{op: loader.OP_REPLACE_SLOT, slot, nodes: []}])
  else replaceRows(document.createDocumentFragment())
  await paint()
  await measure("create", () => {
    const fragment = createRows(count)
    if (resume) patch([{op: loader.OP_REPLACE_SLOT, slot, nodes: fragment}])
    else replaceRows(fragment)
  }, ids, 1)
  const original = rows()
  for (let i = 0; i < count; i += 10) updated.add(ids[i])
  await measure("update", () => {
    const ops = []
    for (let i = 0; i < count; i += 10) {
      const node = original[i].cells[0]
      const value = label(ids[i]) + " !!!"
      if (resume) ops.push({op: loader.OP_SET_TEXT, node, value})
      else node.childNodes[1].nodeValue = value
    }
    if (resume) patch(ops)
  }, ids, updated.size)
  const from = 1, to = count - 2
  const a = original[from], b = original[to]
  ;[ids[from], ids[to]] = [ids[to], ids[from]]
  await measure("swap", () => {
    if (resume) patch([{op: loader.OP_MOVE_NODE, slot, key: key(a), index: to},
      {op: loader.OP_MOVE_NODE, slot, key: key(b), index: from}])
    else {
      const aRange = [a.previousSibling, a, a.nextSibling]
      const bRange = [b.previousSibling, b, b.nextSibling]
      const afterB = b.nextSibling.nextSibling
      for (const node of bRange) body.insertBefore(node, aRange[0])
      for (const node of aRange) body.insertBefore(node, afterB)
    }
  }, ids, 2)
  check(body.rows[from] === b && body.rows[to] === a, "swap row identity")
  selected = ids[0]
  await measure("select", () => {
    const node = body.rows[0].cells[0]
    if (resume) patch([{op: loader.OP_SET_PAINT, node, prop: "className", value: "selected"}])
    else node.className = "selected"
  }, ids, 1)
  await measure("clear", () => {
    if (resume) patch([{op: loader.OP_REPLACE_SLOT, slot, nodes: []}])
    else replaceRows(document.createDocumentFragment())
  }, [], 1)
  return {timings, checksums}
}

window.bench = {click, coldMetrics, domBench}
