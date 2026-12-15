// Typed JS/Wasm ABI & Resource Ownership Bridge (KOV-698 / Web C4).
// Reuses runtime/wasm/loader/keel-wasm-host.mjs while keeping DOM/UI state single-authority in JS.
// Handles exact BigInt i64/u64, UTF-8, Bytes, nested Option/Result, memory.grow reentry,
// scoped borrow invalidation, transfer detachment, (instanceId, slot, generation) handles,
// callback deregistration, partial-init cleanup, and revision-fenced commits.

import { layout, bindHost } from "./keel-wasm-host.mjs";
import { KovaTrapError, Ok, Err, Some, None } from "../../web/esm_runtime.mjs";

const UTF8_ENC = new TextEncoder();
const UTF8_DEC = new TextDecoder("utf-8", { fatal: true });

export { layout, bindHost };

export class GenerationHandleTable {
  constructor(instanceId) {
    this.instanceId = instanceId >>> 0;
    this.slots = new Map();
    this.callbacks = new Map();
    this.nextSlot = 1;
  }

  insertOwned(resource, disposer = null) {
    const slot = this.nextSlot++;
    const prevGen = this.slots.get(slot)?.generation ?? 0;
    const generation = (prevGen + 1) >>> 0;
    this.slots.set(slot, { alive: true, generation, resource, disposer });
    return Object.freeze({ instanceId: this.instanceId, slot, generation });
  }

  resolve(handle) {
    if (!handle || handle.instanceId !== this.instanceId) {
      throw new KovaTrapError("invalid_handle_instance");
    }
    const entry = this.slots.get(handle.slot);
    if (!entry || !entry.alive || entry.generation !== handle.generation) {
      throw new KovaTrapError("stale_or_disposed_handle");
    }
    return entry.resource;
  }

  dispose(handle) {
    const entry = this.slots.get(handle?.slot);
    if (!entry || !entry.alive || entry.generation !== handle.generation || handle.instanceId !== this.instanceId) {
      throw new KovaTrapError("stale_or_disposed_handle");
    }
    entry.alive = false;
    const d = entry.disposer;
    entry.resource = null;
    entry.disposer = null;
    if (d) d();
  }

  registerCallback(fn) {
    const id = this.nextSlot++;
    this.callbacks.set(id, fn);
    return id;
  }

  unregisterCallback(id) {
    return this.callbacks.delete(id);
  }

  invokeCallback(id, ...args) {
    const fn = this.callbacks.get(id);
    if (!fn) throw new KovaTrapError("deregistered_callback");
    return fn(...args);
  }

  disposeAll() {
    this.callbacks.clear();
    const entries = Array.from(this.slots.values()).reverse();
    this.slots.clear();
    for (const e of entries) {
      if (e.alive && e.disposer) {
        e.alive = false;
        e.disposer();
      }
    }
  }
}

export class ScopedBorrowView {
  constructor(memory, ptr, len) {
    this._memory = memory;
    this._initialBuffer = memory.buffer;
    this._ptr = ptr >>> 0;
    this._len = len >>> 0;
    this._released = false;
  }

  readBytes() {
    if (this._released) throw new KovaTrapError("borrowed_view_expired");
    if (this._memory.buffer !== this._initialBuffer) {
      throw new KovaTrapError("borrowed_view_detached_by_memory_grow");
    }
    return new Uint8Array(this._memory.buffer, this._ptr, this._len);
  }

  _invalidate() {
    this._released = true;
  }
}

export function transferUint8ArrayToWasm(sourceArray, wasmMemory, allocFn) {
  if (sourceArray.buffer.detached) {
    throw new KovaTrapError("transferred_buffer_already_detached");
  }
  const len = sourceArray.byteLength;
  const ptr = allocFn(len) >>> 0;
  // Re-acquire fresh view AFTER allocFn in case allocFn triggered memory.grow!
  new Uint8Array(wasmMemory.buffer, ptr, len).set(sourceArray);
  // Detach transferable ArrayBuffer so caller can no longer alias transferred bytes
  if (typeof sourceArray.buffer.transfer === "function") {
    sourceArray.buffer.transfer(0);
  } else {
    structuredClone(sourceArray.buffer, { transfer: [sourceArray.buffer] });
  }
  try {
    new Uint8Array(sourceArray.buffer);
  } catch (err) {
    if (err instanceof TypeError) return { ptr, len, sourceDetached: true };
    throw err;
  }
  throw new KovaTrapError("source_buffer_not_transferable");
}

export function encodeNestedOptionUtf8(optValue) {
  // Encodes Option[Option[String]] deterministically without collapsing None vs Some(None)!
  if (!optValue || optValue.$tag === "None") {
    return Uint8Array.from([0]);
  }
  const inner = optValue.val;
  if (inner && typeof inner === "object" && inner.$tag === "None") {
    return Uint8Array.from([1, 0]);
  }
  const str = inner && typeof inner === "object" && inner.$tag === "Some" ? inner.val : inner;
  const utf8 = UTF8_ENC.encode(String(str));
  const out = new Uint8Array(2 + 4 + utf8.length);
  out[0] = 1;
  out[1] = 1;
  new DataView(out.buffer).setUint32(2, utf8.length, true);
  out.set(utf8, 6);
  return out;
}

export function decodeNestedOptionUtf8(bytes) {
  if (bytes.length === 1 && bytes[0] === 0) return None;
  if (bytes.length === 2 && bytes[0] === 1 && bytes[1] === 0) return Some(None);
  if (bytes.length < 6 || bytes[0] !== 1 || bytes[1] !== 1) {
    throw new KovaTrapError("invalid_nested_option_encoding");
  }
  const len = new DataView(bytes.buffer, bytes.byteOffset, bytes.byteLength).getUint32(2, true);
  if (len !== bytes.length - 6) throw new KovaTrapError("invalid_nested_option_encoding");
  const text = UTF8_DEC.decode(bytes.subarray(6));
  return Some(Some(text));
}

export class RevisionFencedBridge {
  constructor({ instanceId = 1, abiVersion = 1 } = {}) {
    if (abiVersion !== 1) throw new KovaTrapError("abi_version_mismatch");
    this.handles = new GenerationHandleTable(instanceId);
    this.currentRevision = 1;
    this.committedState = null;
  }

  bumpRevision() {
    this.currentRevision += 1;
    return this.currentRevision;
  }

  withBorrowedSlice(memory, ptr, len, consumer) {
    const view = new ScopedBorrowView(memory, ptr, len);
    try {
      return consumer(view);
    } finally {
      view._invalidate();
    }
  }

  async runSuspendableCall(expectedRevision, abortSignal, loaderOrKernelFn, fallbackConfig = null) {
    if (abortSignal?.aborted) {
      this.handles.disposeAll();
      return Err("cancelled_before_start");
    }
    try {
      const val = await loaderOrKernelFn();
      if (abortSignal?.aborted) {
        this.handles.disposeAll();
        return Err("cancelled_during_load");
      }
      if (expectedRevision !== this.currentRevision) {
        return Err("stale_revision_suppressed");
      }
      this.committedState = val;
      return Ok(val);
    } catch (err) {
      if (abortSignal?.aborted) {
        this.handles.disposeAll();
        return Err("cancelled_during_load");
      }
      if (fallbackConfig) {
        if (!fallbackConfig.verifiedSemanticEquivalent) {
          throw new KovaTrapError("unverified_js_fallback_forbidden");
        }
        const fbVal = await fallbackConfig.runJsFallback();
        if (abortSignal?.aborted) {
          this.handles.disposeAll();
          return Err("cancelled_during_load");
        }
        if (expectedRevision !== this.currentRevision) {
          return Err("stale_revision_suppressed");
        }
        this.committedState = fbVal;
        return Ok(fbVal);
      }
      this.handles.disposeAll();
      if (err instanceof WebAssembly.RuntimeError) {
        throw new KovaTrapError("wasm_unreachable_trap", err.message);
      }
      throw err;
    }
  }
}
