import assert from "node:assert/strict"
import {execFileSync} from "node:child_process"
import {mkdtempSync, readFileSync, rmSync} from "node:fs"
import {tmpdir} from "node:os"
import {join} from "node:path"
import test from "node:test"
import {fileURLToPath} from "node:url"
import {gzipSync} from "node:zlib"
import {
  DIRTY_COMPOSITE, DIRTY_LAYOUT, DIRTY_PAINT, DIRTY_TREE,
  OP_INSERT_NODE, OP_MOVE_NODE, OP_REMOVE_NODE, OP_REPLACE_SLOT,
  OP_SET_ATTR, OP_SET_COMPOSITE, OP_SET_PAINT, OP_SET_TEXT,
  applyMountBatch, dispose, resumeKeelRoot,
} from "../../std/wasm/loader/keel-ui-resume.mjs"

const tick = () => new Promise(resolve => setTimeout(resolve, 0))
const settle = async () => {
  for (let at = 0; at < 4; at++) await Promise.resolve()
  await tick()
}

class KeelEvent {
  constructor(type, {bubbles = true} = {}) {
    this.type = type
    this.bubbles = bubbles
    this.target = null
    this.currentTarget = null
    this.defaultPrevented = false
    this.stopped = false
  }

  preventDefault() {
    this.defaultPrevented = true
  }

  stopPropagation() {
    this.stopped = true
  }
}

class DOMNode {
  constructor(document, nodeType) {
    this.ownerDocument = document
    this.nodeType = nodeType
    this.parentNode = null
    this.childNodes = []
    this.listeners = Object.create(null)
  }

  get textContent() {
    return ""
  }

  set textContent(value) {
    for (const child of [...this.childNodes]) this.removeChild(child)
    if (String(value) !== "") this.appendChild(this.ownerDocument.createTextNode(String(value)))
  }

  get nextSibling() {
    const siblings = this.parentNode?.childNodes
    return siblings?.[siblings.indexOf(this) + 1] ?? null
  }

  appendChild(child) {
    return this.insertBefore(child, null)
  }

  insertBefore(child, reference) {
    if (child.parentNode) child.parentNode.removeChild(child)
    const at = reference == null ? this.childNodes.length : this.childNodes.indexOf(reference)
    if (at < 0) throw new Error("insertBefore reference is not a child")
    this.childNodes.splice(at, 0, child)
    child.parentNode = this
    return child
  }

  removeChild(child) {
    const at = this.childNodes.indexOf(child)
    if (at < 0) throw new Error("removeChild target is not a child")
    this.childNodes.splice(at, 1)
    child.parentNode = null
    return child
  }

  addEventListener(type, listener, capture = false) {
    ;(this.listeners[type] ??= []).push({listener, capture})
  }

  removeEventListener(type, listener, capture = false) {
    const list = this.listeners[type]
    if (!list) return
    const at = list.findIndex(entry => entry.listener === listener && entry.capture === capture)
    if (at >= 0) list.splice(at, 1)
  }

  dispatchEvent(event) {
    event.target ??= this
    const path = []
    for (let node = this; node; node = node.parentNode) path.push(node)
    const notify = (nodes, capture) => {
      for (const node of nodes) {
        event.currentTarget = node
        for (const entry of [...(node.listeners[event.type] ?? [])]) {
          if (entry.capture === capture) entry.listener.call(node, event)
        }
        if (event.stopped) break
      }
    }
    notify([...path].reverse(), true)
    if (!event.stopped) notify(event.bubbles ? path : [this], false)
    return !event.defaultPrevented
  }
}

class DOMText extends DOMNode {
  constructor(document, data) {
    super(document, 3)
    this.data = String(data)
  }

  get nodeValue() {
    return this.data
  }

  get textContent() {
    return this.data
  }

  set textContent(value) {
    this.data = String(value)
  }
}

class DOMComment extends DOMNode {
  constructor(document, data) {
    super(document, 8)
    this.data = String(data)
  }

  get nodeValue() {
    return this.data
  }

  get textContent() {
    return this.data
  }
}

class DOMElement extends DOMNode {
  constructor(document, tagName) {
    super(document, 1)
    this.tagName = String(tagName).toUpperCase()
    this.attributes = new Map()
    this.style = {
      transform: "", opacity: "",
      setProperty(name, value) {
        this[name.replace(/-([a-z])/g, (_, letter) => letter.toUpperCase())] = value
      },
    }
    this.scrollTop = 0
    this.scrollLeft = 0
    this._class = ""
  }

  get className() {
    return this._class
  }

  set className(value) {
    this._class = String(value)
    this.attributes.set("class", this._class)
  }

  get textContent() {
    return this.childNodes.filter(child => child.nodeType !== 8).map(child => child.textContent).join("")
  }

  set textContent(value) {
    for (const child of [...this.childNodes]) this.removeChild(child)
    if (String(value) !== "") this.appendChild(this.ownerDocument.createTextNode(String(value)))
  }

  setAttribute(name, value) {
    name = String(name)
    value = String(value)
    this.attributes.set(name, value)
    if (name === "class") this._class = value
  }

  getAttribute(name) {
    name = String(name)
    return this.attributes.has(name) ? this.attributes.get(name) : null
  }

  getAttributeNames() {
    return [...this.attributes.keys()]
  }

  hasAttribute(name) {
    return this.attributes.has(String(name))
  }

  click() {
    return this.dispatchEvent(new KeelEvent("click"))
  }
}

class DOMDocument {
  createElement(tagName) {
    return new DOMElement(this, tagName)
  }

  createTextNode(data) {
    return new DOMText(this, data)
  }

  createComment(data) {
    return new DOMComment(this, data)
  }
}

const entities = {amp: "&", lt: "<", gt: ">", quot: '"', "#39": "'"}
const decodeEntities = value => value.replace(/&(amp|lt|gt|quot|#39);/g, (_, name) => entities[name])

function parseHTML(markup) {
  const document = new DOMDocument()
  const holder = document.createElement("div")
  const stack = [holder]
  const token = /<!--([\s\S]*?)-->|<\/([A-Za-z][\w:-]*)\s*>|<([A-Za-z][\w:-]*)((?:\s+[^\s=/>]+(?:\s*=\s*(?:"[^"]*"|'[^']*'|[^\s>]+))?)*)\s*(\/?)>|([^<]+)/g
  let match
  while ((match = token.exec(markup))) {
    const [, rawComment, closeTag, openTag, rawAttrs, selfClosing, rawText] = match
    const parent = stack.at(-1)
    if (rawComment !== undefined) {
      parent.appendChild(document.createComment(rawComment))
    } else if (closeTag) {
      if (stack.length > 1) stack.pop()
    } else if (openTag) {
      const element = document.createElement(openTag)
      const attributes = /([^\s=]+)(?:\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s>]+)))?/g
      let attribute
      while ((attribute = attributes.exec(rawAttrs ?? ""))) {
        element.setAttribute(attribute[1], decodeEntities(attribute[2] ?? attribute[3] ?? attribute[4] ?? ""))
      }
      parent.appendChild(element)
      if (!selfClosing && !/^(?:img|input)$/i.test(openTag)) stack.push(element)
    } else if (rawText !== undefined) {
      parent.appendChild(document.createTextNode(decodeEntities(rawText)))
    }
  }
  return holder.childNodes.find(node => node.nodeType === 1) ?? holder
}

const allNodes = root => {
  const nodes = []
  const stack = [root]
  while (stack.length) {
    const node = stack.pop()
    nodes.push(node)
    for (let at = node.childNodes.length; at--;) stack.push(node.childNodes[at])
  }
  return nodes
}

const slotElements = (state, id) => {
  const slot = state.slots.get(String(id))
  const list = slot.parent.childNodes
  const start = list.indexOf(slot.start)
  const end = slot.end ? list.indexOf(slot.end) : start + 1
  return list.slice(start + 1, end).filter(node => node.nodeType === 1)
}

test("resume indexes SSR anchors and nodes without recreating the DOM", () => {
  const root = parseHTML(`<main data-keel-node="root">
    <ul>
      <!--k:10-->
      <li data-keel-node="a">A</li>
      <li data-keel-node="b">B</li>
      <li data-keel-node="c">C</li>
      <!--/k:10-->
    </ul>
    <!--k:11-->
    <section data-keel-node="detail"><button data-keel-node="go">Go</button></section>
  </main>`)
  const before = allNodes(root)
  const state = resumeKeelRoot(root, {loadChunk: async () => ({})})

  assert.equal(state.root, root)
  assert.equal(state.slots.get("10").start.nodeType, 8)
  assert.equal(state.slots.get("10").end.nodeType, 8)
  assert.equal(state.slots.get("11").end, null)
  assert.equal(state.nodes.get("a"), before.find(node => node.getAttribute?.("data-keel-node") === "a"))
  assert.equal(state.nodes.get("detail").getAttribute("data-keel-node"), "detail")
  assert.deepEqual(allNodes(root), before)
  assert.equal(state.rootRemounts, 0)
  assert.equal(state.mountOps, 0)
  assert.deepEqual(Object.keys(root.listeners), [])
})

const rowStart = key => `<!--keel-row:${Buffer.from(key).toString("hex")}-->`
const rowHTML = (key, text) => `${rowStart(key)}<div data-keel-node="84321">${text}
  <!--k:31--><i data-keel-node="leaf">${text}</i><!--/k:31-->
</div><b data-keel-node="tail">${text}</b><!--/keel-row-->`

test("keyed rows and repeated templates resolve through their enclosing slots", () => {
  const firstKey = "é:雪"
  const root = parseHTML(`<main>
    <!--k:10--><section><!--k:20-->${rowHTML(firstKey, "A")}${rowHTML("99", "B")}<!--/k:20--></section><!--/k:10-->
    <!--k:11--><section><!--k:20-->${rowHTML(firstKey, "C")}<!--/k:20--></section><!--/k:11-->
  </main>`)
  const state = resumeKeelRoot(root)
  const first = ["10", "20", [firstKey]]
  const second = ["10", "20", ["99"]]
  const other = ["11", "20", [firstKey]]
  const a = state.nodes.get("84321", first)
  const b = state.nodes.get("84321", second)
  const c = state.nodes.get("84321", other)
  const oldLeaf = state.nodes.get("leaf", [...first, "31"])
  const tailA = state.nodes.get("tail", first)
  const tailB = state.nodes.get("tail", second)
  const slot = state.slots.get("20", ["10"])
  assert.equal(state.nodes.has("84321"), false)
  assert.equal(state.slots.has("20"), false)

  applyMountBatch(state, [
    {op: OP_SET_PAINT, nodeId: 84321, prop: "className", value: "ambiguous"},
    {op: OP_SET_PAINT, nodeId: 84321, scope: first, prop: "className", value: "first"},
    {op: OP_MOVE_NODE, slot: 20, scope: ["10"], key: firstKey, index: 1},
  ])
  assert.deepEqual([a.className, b.className, c.className], ["first", "", ""])
  assert.deepEqual(slot.parent.childNodes.filter(node => node.nodeType === 1), [b, tailB, a, tailA])
  assert.deepEqual(slot.parent.childNodes.filter(node => node.nodeType === 8).map(node => node.data),
    ["k:20", "keel-row:3939", "/keel-row", rowStart(firstKey).slice(4, -3), "/keel-row", "/k:20"])

  const replacement = parseHTML("<div data-keel-node='84321'><!--k:31--><em data-keel-node='leaf'></em><!--/k:31--></div>")
  applyMountBatch(state, [
    {op: OP_REPLACE_SLOT, slot: 20, scope: ["10"], key: firstKey, nodes: [replacement]},
    {op: OP_SET_PAINT, nodeId: "leaf", scope: [...first, "31"], prop: "className", value: "updated"},
    {op: OP_REMOVE_NODE, slot: 20, scope: ["10"], key: "99"},
  ])
  assert.equal(oldLeaf.className, "")
  assert.equal(state.nodes.get("84321", first), replacement)
  assert.equal(state.nodes.get("leaf", [...first, "31"]).className, "updated")
  assert.equal(state.nodes.get("tail", first), undefined)
  assert.equal(state.nodes.get("84321", second), undefined)
  assert.equal(state.slots.get("31", second), undefined)
  assert.equal(state.nodes.get("84321", other), c)
  assert.deepEqual(slot.parent.childNodes.filter(node => node.nodeType === 1), [replacement])

  const inserted = parseHTML(`<main>${rowHTML("99", "new")}</main>`)
  applyMountBatch(state, [
    {op: OP_INSERT_NODE, slot: 20, scope: ["10"], nodes: [...inserted.childNodes]},
    {op: OP_MOVE_NODE, slot: 20, scope: ["10"], order: ["99", firstKey]},
  ])
  assert.equal(slot.parent.childNodes.filter(node => node.nodeType === 1)[2], replacement)
  assert.equal(state.nodes.get("leaf", [...second, "31"]).tagName, "I")
})

test("template occurrences without row markers use the enclosing slot path", () => {
  const root = parseHTML(`<main>
    <!--k:1--><span data-keel-node="same"></span><!--/k:1-->
    <!--k:2--><span data-keel-node="same"></span><!--/k:2-->
  </main>`)
  const state = resumeKeelRoot(root)
  assert.equal(state.nodes.get("same"), undefined)
  applyMountBatch(state, [{op: OP_SET_PAINT, nodeId: "same", scope: ["2"], prop: "className", value: "selected"}])
  assert.equal(state.nodes.get("same", ["1"]).className, "")
  assert.equal(state.nodes.get("same", ["2"]).className, "selected")
  applyMountBatch(state, [{op: OP_REPLACE_SLOT, slot: 1, nodes: []}])
  assert.equal(state.nodes.get("same"), state.nodes.get("same", ["2"]))
})

test("move indices apply to the siblings remaining after removal", () => {
  const root = parseHTML(`<main><!--k:10--><i data-keel-node="a"></i><i data-keel-node="b"></i>
    <i data-keel-node="c"></i><!--/k:10--><i data-keel-node="outside"></i></main>`)
  const state = resumeKeelRoot(root)
  const [a, b, c] = ["a", "b", "c"].map(id => state.nodes.get(id))
  const move = (key, index) => applyMountBatch(state, [{op: OP_MOVE_NODE, slot: 10, key, index}])
  move("a", 2)
  assert.deepEqual(slotElements(state, 10), [b, c, a])
  move("c", 0)
  assert.deepEqual(slotElements(state, 10), [c, b, a])
  move("c", 1)
  assert.deepEqual(slotElements(state, 10), [b, c, a])
  for (const index of [-1, 1.5, 3]) move("b", index)
  assert.deepEqual(slotElements(state, 10), [b, c, a])
  assert.equal(state.treeOps, 3)
})

test("first event lazily loads one chunk and invokes the resolved callback once per event", async () => {
  const root = parseHTML(`<main>
    <button data-keel-node="go" data-keel-msg="keel:ui_kit@03:42:eyJ4IjoxfQ">Go</button>
  </main>`)
  const button = root.childNodes.find(node => node.nodeType === 1)
  let release
  const gate = new Promise(resolve => { release = resolve })
  let loads = 0
  const calls = []
  const state = resumeKeelRoot(root, {
    async loadChunk(spec) {
      loads++
      assert.equal(spec, "keel:ui_kit@03")
      await gate
      return {
        42(capture, event, context) {
          calls.push({capture, type: context.type, element: context.element})
          return event.type
        },
      }
    },
  })

  button.click()
  button.click()
  await tick()
  assert.equal(loads, 1, "concurrent events share one pending chunk load")
  release()
  await settle()

  assert.equal(calls.length, 2, "each user event dispatches once after the shared load")
  assert.deepEqual(calls[0].capture, {x: 1})
  assert.equal(calls[0].type, "click")
  assert.equal(calls[0].element, button)

  button.click()
  await settle()
  assert.equal(calls.length, 3)
  assert.equal(loads, 1, "a warm chunk is not loaded again")

  const structured = parseHTML(`<main><button data-keel-on-click="other:cb:payload">Other</button></main>`)
  const other = structured.childNodes.find(node => node.nodeType === 1)
  let otherLoads = 0
  const structuredState = resumeKeelRoot(structured, {
    async loadChunk(spec) {
      otherLoads++
      assert.equal(spec, "other")
      return {cb: capture => calls.push({structured: capture})}
    },
  })
  other.click()
  await settle()
  assert.equal(otherLoads, 1)
  assert.deepEqual(calls.at(-1), {structured: "payload"})
  assert.equal(state.rootRemounts, 0)
  assert.equal(structuredState.rootRemounts, 0)
})

test("exact events decode percent captures and register event types introduced by patches", async () => {
  const root = parseHTML(`<main><!--k:1--><button data-keel-node="events"
    data-keel-msg="legacy:go" data-keel-on-click="named:click:%7B%22name%22%3A%22caf%C3%A9%22%7D"
    data-keel-on-input="named:input:42" data-keel-on-blur="named:blur:YWJj"
    data-keel-on-change="named:change:%5Bplain%20text"
    data-keel-on-focus="named:focus:%E0%A4%A">Go</button><!--/k:1--></main>`)
  const calls = []
  const loads = []
  const state = resumeKeelRoot(root, {
    loadChunk(chunk) {
      loads.push(chunk)
      return Object.fromEntries(["click", "input", "blur", "change", "focus", "paint-ready"].map(type =>
        [type, capture => calls.push([type, capture])]))
    },
  })
  const button = state.nodes.get("events")
  for (const type of ["click", "input", "blur", "change", "focus"])
    button.dispatchEvent(new KeelEvent(type, {bubbles: false}))
  await settle()
  assert.deepEqual(loads, ["named"])
  assert.deepEqual(calls, [["click", {name: "café"}], ["input", 42], ["blur", "YWJj"], ["change", "[plain text"]])

  const inserted = parseHTML('<i data-keel-on-paint-ready="named:paint-ready:true"></i>')
  applyMountBatch(state, [{op: OP_INSERT_NODE, slot: 1, node: inserted}])
  inserted.dispatchEvent(new KeelEvent("paint-ready", {bubbles: false}))
  await settle()
  assert.deepEqual(calls.at(-1), ["paint-ready", true])
})

function emittedResumeFixture() {
  const binary = process.env.KEEL_SSR_TEST_BINARY
  if (binary) return execFileSync(binary, ["--emit-resume-fixture"], {encoding: "utf8"})
  const work = mkdtempSync(join(tmpdir(), "keel-resume-"))
  try {
    const fixture = join(work, "view-ssr")
    const cwd = fileURLToPath(new URL("../..", import.meta.url))
    execFileSync(process.env.CXX ?? "c++", [
      "-std=c++23", "-Iinclude", "src/view_backend/html_emitter.cpp",
      "src/view_backend/view_hir.cpp", "tests/test_view_ssr_html.cpp", "-o", fixture,
    ], {cwd})
    return execFileSync(fixture, ["--emit-resume-fixture"], {encoding: "utf8"})
  } finally {
    rmSync(work, {recursive: true, force: true})
  }
}

test("C++ SSR output resumes scoped rows, text, and exact event callbacks", async () => {
  const root = parseHTML(emittedResumeFixture())
  const calls = []
  const state = resumeKeelRoot(root, {
    loadChunk(chunk) {
      return {
        4294967296: (capture, event) => calls.push([chunk, event.type, capture]),
        4294967297: (capture, event) => calls.push([chunk, event.type, capture]),
      }
    },
  })
  const listScope = ["74001"]
  const firstKey = "id:42--!>"
  const rowScope = key => [...listScope, "74002", [key], "84321"]
  const first = state.nodes.get(84321, rowScope(firstKey))
  const second = state.nodes.get(84321, rowScope("id:99"))
  assert.deepEqual(Object.keys(root.listeners), ["click", "input"])
  first.click()
  first.dispatchEvent(new KeelEvent("input"))
  await settle()
  assert.deepEqual(calls, [["31", "click", "\"<>&':--!>"], ["32", "input", "static: café"]])

  applyMountBatch(state, [
    {op: OP_SET_TEXT, nodeId: 84321, scope: rowScope(firstKey), value: "patched"},
    {op: OP_MOVE_NODE, slot: 74002, scope: listScope, key: firstKey, index: 1},
  ])
  assert.equal(first.textContent, "patched")
  assert.equal(second.textContent, "other")
  assert.deepEqual(first.parentNode.childNodes.filter(node => node.nodeType === 1), [second, first])
  assert.equal(state.rootRemounts, 0)
})

test("all dirty tiers patch in place with exact counters and zero root remounts", () => {
  const root = parseHTML(`<main data-keel-node="root">
    <div data-keel-node="box"></div>
    <span data-keel-node="label"><!--k:label-->old<!--/k:label--></span>
    <a data-keel-node="link" href="/old">link</a>
    <ul>
      <!--k:10-->
      <li data-keel-node="a">A</li>
      <li data-keel-node="b">B</li>
      <li data-keel-node="c">C</li>
      <!--/k:10-->
      <li data-keel-node="outside">outside</li>
    </ul>
  </main>`)
  const state = resumeKeelRoot(root, {loadChunk: async () => ({})})
  const box = state.nodes.get("box")
  const label = state.nodes.get("label")
  const link = state.nodes.get("link")
  const a = state.nodes.get("a")
  const b = state.nodes.get("b")
  const c = state.nodes.get("c")
  const outside = state.nodes.get("outside")
  const d = root.ownerDocument.createElement("li")
  d.setAttribute("data-keel-node", "d")
  d.textContent = "D"

  const trace = applyMountBatch(state, [
    {op: OP_SET_COMPOSITE, nodeId: "box", prop: "transform", value: "translateX(10px)"},
    {op: OP_SET_COMPOSITE, nodeId: "box", prop: "opacity", value: "0.5"},
    {op: OP_SET_COMPOSITE, nodeId: "box", prop: "scrollTop", value: 12},
    {op: OP_SET_COMPOSITE, nodeId: "box", prop: "scrollLeft", value: 7},
    {op: OP_SET_PAINT, nodeId: "box", prop: "backgroundColor", value: "red"},
    {op: OP_SET_PAINT, nodeId: "box", prop: "color", value: "white"},
    {op: OP_SET_PAINT, nodeId: "box", prop: "borderColor", value: "black"},
    {op: OP_SET_PAINT, nodeId: "box", prop: "className", value: "active"},
    {op: OP_SET_TEXT, nodeId: "label", value: "fresh"},
    {op: OP_SET_ATTR, nodeId: "link", attr: "href", value: "https://keel.dev/docs"},
    {op: OP_MOVE_NODE, slot: "10", key: "c", index: 0},
    {op: OP_INSERT_NODE, slot: "10", node: d, index: 2},
    {op: OP_REMOVE_NODE, slot: "10", key: "b"},
  ])
  assert.equal(trace, state.trace)
  assert.deepEqual(trace, {
    mountOps: 13, compositeOps: 4, paintOps: 4, layoutOps: 2, treeOps: 3, rootRemounts: 0,
  })
  assert.equal(box.style.transform, "translateX(10px)")
  assert.equal(box.style.opacity, "0.5")
  assert.equal(box.scrollTop, 12)
  assert.equal(box.scrollLeft, 7)
  assert.equal(box.style.backgroundColor, "red")
  assert.equal(box.style.color, "white")
  assert.equal(box.style.borderColor, "black")
  assert.equal(box.className, "active")
  assert.equal(label.textContent, "fresh")
  assert.equal(link.getAttribute("href"), "https://keel.dev/docs")
  assert.deepEqual(slotElements(state, "10"), [c, a, d])
  assert.equal(b.parentNode, null)
  assert.equal(c, state.nodes.get("c"))
  assert.equal(a, state.nodes.get("a"))
  assert.equal(d, state.nodes.get("d"))
  assert.equal(d.parentNode, state.slots.get("10").parent)
  assert.equal(outside.parentNode, state.slots.get("10").parent)
  assert.equal(state.rootRemounts, 0)

  const replacement = root.ownerDocument.createElement("li")
  replacement.setAttribute("data-keel-node", "d2")
  replacement.textContent = "D2"
  applyMountBatch(state, {ops: [{op: OP_REPLACE_SLOT, slot: "10", nodes: [replacement]}]})
  assert.deepEqual(slotElements(state, "10"), [replacement])
  assert.equal(state.nodes.get("d2"), replacement)
  assert.equal(state.nodes.has("a"), false)
  assert.equal(state.nodes.has("c"), false)
  assert.equal(state.nodes.has("d"), false)
  assert.equal(outside.parentNode, state.slots.get("10").parent)
  assert.deepEqual(trace, {
    mountOps: 14, compositeOps: 4, paintOps: 4, layoutOps: 2, treeOps: 4, rootRemounts: 0,
  })
  assert.equal(DIRTY_COMPOSITE, 0)
  assert.equal(DIRTY_PAINT, 1)
  assert.equal(DIRTY_LAYOUT, 2)
  assert.equal(DIRTY_TREE, 3)
})

test("text, URL, and message decoding fail closed", async () => {
  const root = parseHTML(`<main>
    <span data-keel-node="label"><!--k:label--><!--/k:label--></span>
    <a data-keel-node="href" href="/safe">safe</a>
    <img data-keel-node="src">
    <button data-keel-node="bad1" data-keel-msg="garbage">1</button>
    <button data-keel-node="bad2" data-keel-msg="keel:ui@1:42:{bad json}">2</button>
    <button data-keel-node="bad3" data-keel-msg="keel:ui@1:__proto__:e30">3</button>
    <button data-keel-node="bad4" data-keel-msg="keel:ui@1:42:eyJfX3Byb3RvX18iOnsiYSI6MX19">4</button>
    <button data-keel-node="bad5" data-keel-on-click="keel:ui@1:constructor:e30">5</button>
  </main>`)
  let loads = 0
  const state = resumeKeelRoot(root, {
    loadChunk() {
      loads++
      return Promise.resolve({})
    },
  })
  const label = state.nodes.get("label")
  const href = state.nodes.get("href")
  const src = state.nodes.get("src")

  applyMountBatch(state, [
    {op: OP_SET_TEXT, nodeId: "label", value: "<img src=x onerror=alert(1)>"},
    {op: OP_SET_ATTR, nodeId: "href", attr: "href", value: "javascript:alert(1)"},
    {op: OP_SET_ATTR, nodeId: "href", attr: "href", value: "data:text/html,<script>x</script>"},
    {op: OP_SET_ATTR, nodeId: "href", attr: "href", value: "java\nscript:alert(1)"},
    {op: OP_SET_ATTR, nodeId: "href", attr: "href", value: "//evil.example/x"},
    {op: OP_SET_ATTR, nodeId: "src", attr: "src", value: "javascript:alert(1)"},
    {op: OP_SET_ATTR, nodeId: "href", attr: "__proto__", value: "/polluted"},
    {op: OP_SET_ATTR, nodeId: "href", attr: "href", value: "https://keel.dev/ok"},
  ])
  assert.equal(label.textContent, "<img src=x onerror=alert(1)>")
  assert.equal(label.childNodes.some(child => child.nodeType === 1), false)
  assert.equal(href.getAttribute("href"), "https://keel.dev/ok")
  assert.equal(src.getAttribute("src"), null)
  assert.equal(Object.prototype.polluted, undefined)

  for (const id of ["bad1", "bad2", "bad3", "bad4", "bad5"]) state.nodes.get(id).click()
  await settle()
  await settle()
  assert.equal(loads, 0)
  assert.equal(Object.prototype.polluted, undefined)
  assert.doesNotThrow(() => applyMountBatch(state, [{op: OP_SET_ATTR, nodeId: "href", attr: "src", value: null}]))
  assert.doesNotThrow(() => applyMountBatch(state, [{op: 99, nodeId: "href"}]))
})

test("text patches preserve inner anchors, siblings, and void-element text fields", () => {
  const root = parseHTML(`<main>
    <!--k:9--><div data-keel-node="9"><!--k:9-->old<!--/k:9-->
      <b data-keel-node="sibling">untouched</b>
    </div><!--/k:9-->
    <span data-keel-node="missing">keep me</span>
    <img data-keel-node="image" src="/safe" alt="old">
    <input data-keel-node="input" value="old">
  </main>`)
  const state = resumeKeelRoot(root)
  const label = state.nodes.get(9, ["9"])
  const range = state.slots.get(9, ["9"])
  const sibling = state.nodes.get("sibling")
  applyMountBatch(state, [
    {op: OP_SET_TEXT, nodeId: 9, scope: ["9"], value: "<b>fresh</b>"},
    {op: OP_SET_TEXT, nodeId: "missing", value: "ignored"},
    {op: OP_SET_TEXT, nodeId: "image", value: "new alt"},
    {op: OP_SET_TEXT, nodeId: "input", value: "new input"},
  ])
  assert.deepEqual(label.childNodes.slice(0, 3), [range.start, range.start.nextSibling, range.end])
  assert.equal(range.start.nextSibling.nodeType, 3)
  assert.equal(range.start.nextSibling.data, "<b>fresh</b>")
  assert.equal(state.nodes.get("missing").textContent, "keep me")
  assert.equal(state.nodes.get("image").getAttribute("alt"), "new alt")
  assert.equal(state.nodes.get("image").getAttribute("src"), "/safe")
  assert.equal(state.nodes.get("input").value, "new input")
  assert.equal(state.layoutOps, 3)
  applyMountBatch(state, [{op: OP_REPLACE_SLOT, slot: 9, scope: ["9"], nodes: [root.ownerDocument.createTextNode("again")]}])
  assert.equal(range.start.nextSibling.data, "again")
  assert.equal(range.start.nextSibling.nextSibling, range.end)
  assert.equal(sibling.parentNode, label)
  assert.equal(sibling.textContent, "untouched")
})

test("reactive patches cover SSR web attributes and CSS properties", () => {
  const root = parseHTML(`<main><a data-keel-node="link"></a><img data-keel-node="image"></main>`)
  const state = resumeKeelRoot(root)
  const link = state.nodes.get("link")
  const image = state.nodes.get("image")
  const attributes = {href: "/docs", rel: "nofollow noopener", "aria-label": 'Read "docs"', "data-testid": "guide"}
  const paint = {backgroundColor: "red", color: "blue", borderColor: "black", boxShadow: "none", borderRadius: "3px"}
  const layout = {
    width: "20px", height: "30px", minWidth: "5px", minHeight: "5px", maxWidth: "40px", maxHeight: "50px",
    padding: "4px", margin: "6px", gap: "2px", flex: "1", flexDirection: "row", alignItems: "center",
    justifyContent: "flex-end", fontFamily: "serif", fontSize: "16px", borderWidth: "1px",
  }
  const styles = (values, op) => Object.entries(values).map(([name, value]) => ({
    op, nodeId: "link", prop: name.replace(/[A-Z]/g, letter => "-" + letter.toLowerCase()), value,
  }))
  applyMountBatch(state, [
    ...Object.entries(attributes).map(([attr, value]) => ({op: OP_SET_ATTR, nodeId: "link", attr, value})),
    {op: OP_SET_ATTR, nodeId: "image", attr: "src", value: "https://example.test/img.png"},
    ...styles({transform: "translateX(2px)", opacity: "0.4"}, OP_SET_COMPOSITE),
    ...styles({...layout, ...paint}, OP_SET_PAINT),
  ])
  for (const [name, value] of Object.entries(attributes)) assert.equal(link.getAttribute(name), value)
  for (const [name, value] of Object.entries({...layout, ...paint})) assert.equal(link.style[name], value)
  assert.equal(link.style.transform, "translateX(2px)")
  assert.equal(link.style.opacity, "0.4")
  assert.equal(state.layoutOps, Object.keys(layout).length + 5)
  assert.equal(state.paintOps, Object.keys(paint).length)
  const operations = state.mountOps
  for (const value of ["javascript:x", "data:image/png;base64,x", "/\\example.test/x", "/\t/example.test/x",
    "//example.test/x", "https://example.test/ x", "https://example.test/\0x", "&#106;avascript:x"]) {
    applyMountBatch(state, [
      {op: OP_SET_ATTR, nodeId: "image", attr: "src", value},
      {op: OP_SET_ATTR, nodeId: "link", attr: "href", value},
    ])
  }
  applyMountBatch(state, [
    {op: OP_SET_PAINT, nodeId: "link", prop: "backgroundImage", value: "url(https://example.test/x)"},
    {op: OP_SET_PAINT, nodeId: "link", prop: "width", value: "1px; color:red"},
    {op: OP_SET_COMPOSITE, nodeId: "link", prop: "transform", value: "expression(alert(1))"},
    {op: OP_SET_ATTR, nodeId: "link", attr: "onclick", value: "alert(1)"},
  ])
  assert.equal(state.mountOps, operations)
  assert.equal(link.getAttribute("href"), "/docs")
  assert.equal(image.getAttribute("src"), "https://example.test/img.png")
})

test("dispose removes delegated listeners and resume remains zero-remount", async () => {
  const root = parseHTML(`<main><!--k:1--><button data-keel-node="go" data-keel-msg="chunk:cb:now">Go</button><!--/k:1--></main>`)
  let loads = 0
  const state = resumeKeelRoot(root, {
    loadChunk() {
      loads++
      return Promise.resolve({cb: () => {}})
    },
  })
  assert.equal(root.listeners.click.length, 1)
  state.dispose()
  assert.equal(Object.values(root.listeners).every(list => list.length === 0), true)
  const inserted = parseHTML('<button data-keel-on-focus="chunk:cb:late"></button>')
  applyMountBatch(state, [{op: OP_INSERT_NODE, slot: 1, node: inserted}])
  assert.equal(inserted.parentNode, root)
  assert.equal(root.listeners.focus, undefined)
  root.childNodes.find(node => node.nodeType === 1).click()
  await settle()
  assert.equal(loads, 0)
  assert.doesNotThrow(() => dispose(state))
  assert.equal(state.rootRemounts, 0)
})

test("gzip byte budget and reported size", () => {
  const source = readFileSync(new URL("../../std/wasm/loader/keel-ui-resume.mjs", import.meta.url))
  const compressed = gzipSync(source)
  console.log(`keel-ui-resume: ${source.length} bytes raw, ${compressed.length} bytes gzip`)
  assert.ok(compressed.length <= 3500, `gzip is ${compressed.length} bytes`)
})
