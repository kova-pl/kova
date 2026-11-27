// Regenerate the browser module from the repository root with:
// npx --yes terser@5.51.4 std/wasm/loader/keel-ui-resume.src.mjs --module -c passes=3 -m -o std/wasm/loader/keel-ui-resume.mjs

export const DIRTY_COMPOSITE = 0, DIRTY_PAINT = 1, DIRTY_LAYOUT = 2, DIRTY_TREE = 3
export const OP_SET_COMPOSITE = 0, OP_SET_PAINT = 1, OP_SET_TEXT = 2, OP_SET_ATTR = 3
export const OP_REPLACE_SLOT = 4, OP_INSERT_NODE = 5, OP_MOVE_NODE = 6, OP_REMOVE_NODE = 7

const unsafe = /^(?:__proto__|constructor|prototype)$/
const eventPrefix = "data-keel-on-"
const legacyEvent = "data-keel-msg"
const structured = /^\s*[{[]/
const element = node => node?.nodeType === 1
const children = node => Array.from(node.childNodes)
const attr = (node, name) => node.getAttribute(name)
const localId = node => element(node) ? attr(node, "data-keel-node") : null
const utf8 = new TextDecoder("utf-8", {fatal: true, ignoreBOM: true})
const tiers = ["compositeOps", "paintOps", "layoutOps", "treeOps"]
const count = (state, tier) => {
  state.mountOps = ++state.trace.mountOps
  state[tiers[tier]] = ++state.trace[tiers[tier]]
}

function captureValue(text, legacy = false) {
  try {
    return JSON.parse(text, (key, value) => {
      if (unsafe.test(key)) throw new Error()
      return value
    })
  } catch (error) {
    if (!(error instanceof SyntaxError) || (legacy && structured.test(text))) throw error
    return text
  }
}

function legacyCapture(text) {
  if (structured.test(text)) return captureValue(text, true)
  let decoded
  try {
    const bytes = atob(text.replace(/-/g, "+").replace(/_/g, "/"))
    decoded = utf8.decode(Uint8Array.from(bytes, char => char.charCodeAt(0)))
  } catch {
    return text
  }
  return captureValue(decoded, true)
}

async function dispatch(state, record, target, event, exact) {
  const [, chunk, callback, capture] =
    /^((?:keel:)?[^:\s\x00-\x1f]+):([\w$][\w$.\-]*)(?::([\s\S]*))?$/.exec(record.trim()) ?? []
  if (!chunk || unsafe.test(callback)) return
  const value = capture ? (exact ? captureValue(decodeURIComponent(capture)) : legacyCapture(capture)) : undefined
  let pending = state.loading.get(chunk)
  if (!pending) {
    pending = Promise.resolve().then(() => state.options.loadChunk(chunk))
    state.loading.set(chunk, pending)
    pending.catch(() => state.loading.delete(chunk))
  }
  const loaded = await pending
  if (state.disposed) return
  const handler = typeof loaded === "function" ? loaded : loaded?.[callback] ?? loaded?.callback ?? loaded?.handler
  await handler?.call(loaded, value, event, {element: target, event, type: event.type, chunk, callback, capture: value})
}

function listen(state, type) {
  if (state.disposed || state.listeners.has(type)) return
  const listener = event => {
    for (let node = event.target; node; node = node.parentNode) {
      if (element(node)) {
        const exact = attr(node, eventPrefix + type)
        const record = exact ?? attr(node, legacyEvent)
        if (record !== null) return dispatch(state, record, node, event, exact !== null).catch(() => {})
      }
      if (node === state.root) break
    }
  }
  state.root.addEventListener(type, listener, true)
  state.listeners.set(type, listener)
}

export function dispose(state) {
  if (!state || state.disposed) return
  state.disposed = true
  for (const [type, listener] of state.listeners) state.root.removeEventListener(type, listener, true)
  state.listeners.clear()
  state.loading.clear()
}

// Scope paths are outermost first. Slot IDs are strings and [key] selects a row.
// Bare IDs continue to resolve when there is a single occurrence.
class Occurrences extends Map {
  byId = new Map()

  get(id, scope) {
    if (id == null) return
    id = String(id)
    if (scope == null) return super.get(id)
    const entries = this.byId.get(id)?.get(JSON.stringify(scope))
    if (entries?.size === 1) return entries.values().next().value
  }

  refresh(id, paths) {
    if (paths.size === 1) {
      const entries = paths.values().next().value
      if (entries.size === 1) return this.set(id, entries.values().next().value)
    }
    this.delete(id)
  }

  add(id, scope, value) {
    let paths = this.byId.get(id)
    if (!paths) this.byId.set(id, paths = new Map())
    const path = JSON.stringify(scope)
    let entries = paths.get(path)
    if (!entries) paths.set(path, entries = new Set())
    entries.add(value)
    this.refresh(id, paths)
    return () => {
      entries.delete(value)
      if (!entries.size) paths.delete(path)
      if (!paths.size) this.byId.delete(id)
      this.refresh(id, paths)
    }
  }
}

function pairAnchors(nodes) {
  const opens = [], anchors = new Map()
  for (const node of nodes) {
    if (node.nodeType !== 8) continue
    const match = /^(\/?)(?:k:([\w.-]+)|keel-row(?::((?:[0-9a-f]{2})*))?)$/.exec(node.data.trim())
    if (!match) continue
    const [, close, id, hex] = match
    if (close) {
      const last = opens.at(-1)
      if (hex === undefined && last && last.id === id) opens.pop().end = node
    } else if (id || hex !== undefined) {
      let key
      if (!id) {
        try {
          key = utf8.decode(Uint8Array.from(hex.match(/../g) ?? [], byte => parseInt(byte, 16)))
        } catch {
          continue
        }
      }
      const range = {id, key, start: node, end: null, parent: node.parentNode}
      opens.push(range)
      anchors.set(node, range)
    }
  }
  return anchors
}

function indexSubtree(state, nodes, scope) {
  const anchors = pairAnchors(nodes)
  const scopes = []
  for (const node of nodes) {
    if (node === scopes.at(-1)?.end) scope = scopes.pop().scope
    const range = anchors.get(node)
    if (range) {
      const inner = range.end ? scope.concat([range.id ?? [range.key]]) : scope
      range.inner = inner
      if (range.id) state.entries.set(node, state.slots.add(range.id, scope, range))
      else if (range.end) state.rows.set(node, range)
      if (range.end) {
        scopes.push({end: range.end, scope})
        scope = inner
      }
    }
    if (element(node)) {
      const id = localId(node)
      if (id) state.entries.set(node, state.nodes.add(id, scope, node))
      for (const name of node.getAttributeNames()) {
        if (name === legacyEvent) {
          for (const type of ["click", "input", "change", "submit", "keydown"]) listen(state, type)
        } else if (name.startsWith(eventPrefix)) {
          const type = name.slice(eventPrefix.length)
          if (/^[a-z][a-z0-9-]*$/.test(type)) listen(state, type)
        }
      }
      indexSubtree(state, node.childNodes, scope)
    }
  }
}

function unindexSubtree(state, node) {
  state.entries.get(node)?.()
  state.entries.delete(node)
  state.rows.delete(node)
  for (const child of node.childNodes) unindexSubtree(state, child)
}

export function resumeKeelRoot(root, options = {}) {
  if (!element(root)) throw new TypeError("keel: root element required")
  const trace = {mountOps: 0, compositeOps: 0, paintOps: 0, layoutOps: 0, treeOps: 0, rootRemounts: 0}
  const state = {
    ...trace, trace, root, options, nodes: new Occurrences(), slots: new Occurrences(),
    entries: new WeakMap(), rows: new WeakMap(), listeners: new Map(), loading: new Map(),
  }
  state.dispose = () => dispose(state)
  indexSubtree(state, [root], [])
  return state
}

const styles = new Map()
for (const [tier, names] of [
  "transform opacity",
  "background-color color border-color box-shadow border-radius",
  "width height min-width min-height max-width max-height padding margin gap flex flex-direction align-items justify-content font-family font-size border-width",
].entries()) {
  for (const name of names.split(" ")) styles.set(name.replaceAll("-", ""), [name, tier])
}
const direct = {scrolltop: "scrollTop", scrollleft: "scrollLeft", classname: "className"}
const valueOf = (op, key) => op.value ?? op.text ?? op[key]
const prop = op => String(op.prop ?? op.property ?? op.attr ?? "").replace(/[^a-z0-9]/gi, "").toLowerCase()

function patchNode(state, op) {
  const node = element(op.node) ? op.node : state.nodes.get(op.nodeId ?? op.key, op.scope)
  if (!node) return
  const name = prop(op)
  const value = valueOf(op, name)
  let tier = Math.min(op.op, DIRTY_LAYOUT)
  switch (op.op) {
    case OP_SET_COMPOSITE:
    case OP_SET_PAINT: {
      const css = styles.get(name)
      tier = css?.[1] ?? (name === "classname" ? DIRTY_PAINT : DIRTY_COMPOSITE)
      if ((tier === DIRTY_COMPOSITE) !== (op.op === OP_SET_COMPOSITE)) return
      if (css) {
        const text = String(value ?? "")
        if (/[;{}\\]|(?:url|expression)\s*\(/i.test(text)) return
        node.style.setProperty(css[0], text)
      } else if (Object.hasOwn(direct, name)) {
        node[direct[name]] = name === "classname" ? String(value ?? "") : value
      } else return
      break
    }
    case OP_SET_TEXT: {
      const text = String(value ?? "")
      if (node.tagName === "IMG") node.setAttribute("alt", text)
      else if (node.tagName === "INPUT") node.value = text
      else {
        const id = localId(node)
        const ranges = Array.from(pairAnchors(node.childNodes).values())
        const matches = ranges.filter(range => range.id === id && range.end)
        if (matches.length !== 1) return
        const range = matches[0]
        removeNodes(state, node, contents(range))
        if (text) node.insertBefore(node.ownerDocument.createTextNode(text), range.end)
      }
      break
    }
    case OP_SET_ATTR: {
      const name = String(op.attr ?? op.prop ?? op.property ?? "").toLowerCase()
      const value = valueOf(op, name)
      if (!/^(?:href|src|rel|aria-label|data-testid)$/.test(name) || value == null) return
      const text = String(value)
      if ((name === "href" || name === "src") && text &&
          (/[\\\x00-\x20\x7f]/.test(text) || !/^(?:https?:\/\/|\/(?!\/)|\.\/|#)/i.test(text))) return
      node.setAttribute(name, text)
    }
  }
  count(state, tier)
}

function contents(range) {
  const siblings = children(range.parent)
  const start = siblings.indexOf(range.start), end = range.end ? siblings.indexOf(range.end) : start + 1
  if (start >= 0 && end > start) return siblings.slice(start + 1, end)
}

function siblingUnits(state, nodes) {
  const units = []
  for (let index = 0; index < nodes.length; index++) {
    const node = nodes[index]
    const row = state.rows.get(node)
    if (row) {
      const end = nodes.indexOf(row.end, index + 1)
      if (end < 0) return
      units.push({range: row, start: node, key: row.key, nodes: nodes.slice(index, end + 1)})
      index = end
    } else if (element(node)) {
      units.push({start: node, nodes: [node], key: localId(node)})
    }
  }
  return units
}


function getUnit(units, key, node) {
  const matches = units.filter(unit => node ? unit.start === node : key != null && unit.key === String(key))
  if (matches.length === 1) return matches[0]
}

function insertionPoint(units, index, end) {
  index = index == null ? units.length : Number(index)
  if (Number.isInteger(index) && index >= 0 && index <= units.length) return units[index]?.start ?? end
}

function removeNodes(state, parent, nodes) {
  for (const node of nodes) {
    unindexSubtree(state, node)
    parent.removeChild(node)
  }
}

function changeTree(state, op) {
  let range = state.slots.get(op.slot ?? op.slotId, op.scope)
  if (!range) return
  let nodes = contents(range)
  if (!nodes) return
  const {parent} = range
  const end = range.end ?? range.start.nextSibling ?? null
  const units = siblingUnits(state, nodes)
  if (!units) return
  const find = key => getUnit(units, key)
  const order = op.order ?? op.keys
  if (op.op === OP_MOVE_NODE && order) {
    const ordered = Array.from(order, find)
    if (ordered.includes(undefined) || new Set(ordered).size !== ordered.length) return
    for (const unit of ordered)
      for (const node of unit.nodes) parent.insertBefore(node, end)
  } else if (op.op === OP_MOVE_NODE || op.op === OP_REMOVE_NODE) {
    const unit = getUnit(units, op.key ?? op.nodeId ?? op.id, element(op.node) ? op.node : null)
    if (!unit) return
    if (op.op === OP_REMOVE_NODE) removeNodes(state, parent, unit.nodes)
    else {
      const before = insertionPoint(units.filter(other => other !== unit), op.index, end)
      if (before === undefined) return
      for (const node of unit.nodes) parent.insertBefore(node, before)
    }
  } else {
    const replacing = op.op === OP_REPLACE_SLOT
    if (replacing && op.key != null) {
      range = find(op.key)?.range
      if (!range) return
      nodes = contents(range)
    }
    const before = replacing ? range.end ?? end : insertionPoint(units, op.index, end)
    if (before === undefined) return
    const input = op.nodes ?? op.children ?? op.node ?? op.value
    const added = (Array.isArray(input) ? input : [input])
      .flatMap(node => node?.nodeType === 11 ? children(node) : node?.nodeType ? [node] : [])
    if (replacing) removeNodes(state, parent, nodes)
    else if (!added.length) return
    for (const node of added) {
      parent.insertBefore(node, before)
      unindexSubtree(state, node)
    }
    indexSubtree(state, added, range.inner)
  }
  count(state, DIRTY_TREE)
}

export function applyMountBatch(state, batch) {
  const operations = Array.isArray(batch) ? batch : batch?.ops
  if (state?.root && operations?.[Symbol.iterator])
    for (const op of operations) {
      try {
        if (Number.isInteger(op?.op) && op.op >= 0 && op.op <= 7)
          (op.op < 4 ? patchNode : changeTree)(state, op)
      } catch (error) {
        state.lastError = error
      }
    }
  return state?.trace ?? null
}
