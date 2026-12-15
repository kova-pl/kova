// Typed JS/Wasm ABI & Resource Ownership Bridge (KOV-698 / KOV-1701 / Web C4).
// Reuses runtime/wasm/loader/keel-wasm-host.mjs while keeping DOM/UI state single-authority in JS.
// Handles exact BigInt i64/u64, UTF-8, Bytes, nested Option/Result, memory.grow reentry,
// scoped borrow invalidation, transfer detachment, (instanceId, slot, generation) handles,
// callback deregistration, revision-scoped partial-init cleanup, disposer error isolation,
// and revision-fenced commits.

import { layout, bindHost } from "./keel-wasm-host.mjs";
import { KovaTrapError, Ok, Err, Some, None } from "../../web/esm_runtime.mjs";

const UTF8_ENC = new TextEncoder();
const UTF8_DEC = new TextDecoder("utf-8", { fatal: true });

export { layout, bindHost };

export class GenerationHandleTable {
  constructor(instanceId, initialRevision = 0) {
    this.instanceId = instanceId >>> 0;
    this.slots = new Map();
    this.callbacks = new Map();
    this.callbackMeta = new Map();
    this.nextSlot = 1;
    this.currentRevision = initialRevision;
    this._scopedRevision = undefined;
  }

  _defaultRevision() {
    return this._scopedRevision !== undefined ? this._scopedRevision : this.currentRevision;
  }

  withRevisionScope(revision, fn) {
    const prev = this._scopedRevision;
    this._scopedRevision = revision;
    try {
      return fn();
    } finally {
      this._scopedRevision = prev;
    }
  }

  insertOwned(resource, disposer = null, ownerRevision = this._defaultRevision()) {
    const slot = this.nextSlot++;
    const prevGen = this.slots.get(slot)?.generation ?? 0;
    const generation = (prevGen + 1) >>> 0;
    this.slots.set(slot, {
      alive: true,
      generation,
      resource,
      disposer,
      ownerRevision,
      committed: false,
    });
    return Object.freeze({ instanceId: this.instanceId, slot, generation });
  }

  allocate(resource, disposer = null, ownerRevision = this._defaultRevision()) {
    return this.insertOwned(resource, disposer, ownerRevision);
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
    this.slots.delete(handle.slot);
    if (d) d();
  }

  registerCallback(fn, ownerRevision = this._defaultRevision()) {
    const id = this.nextSlot++;
    this.callbacks.set(id, fn);
    this.callbackMeta.set(id, { ownerRevision, committed: false });
    return id;
  }

  unregisterCallback(id) {
    this.callbackMeta.delete(id);
    return this.callbacks.delete(id);
  }

  invokeCallback(id, ...args) {
    const fn = this.callbacks.get(id);
    if (!fn) throw new KovaTrapError("deregistered_callback");
    return fn(...args);
  }

  commitRevision(revision) {
    for (const entry of this.slots.values()) {
      if (entry.alive && entry.ownerRevision === revision) {
        entry.committed = true;
      }
    }
    for (const [id, meta] of this.callbackMeta.entries()) {
      if (this.callbacks.has(id) && meta.ownerRevision === revision) {
        meta.committed = true;
      }
    }
  }

  disposeWhere(predicate) {
    for (const [id, meta] of Array.from(this.callbackMeta.entries())) {
      if (predicate(meta)) {
        this.callbackMeta.delete(id);
        this.callbacks.delete(id);
      }
    }
    const disposers = [];
    for (const [slot, entry] of Array.from(this.slots.entries()).reverse()) {
      if (predicate(entry)) {
        this.slots.delete(slot);
        if (entry.alive) {
          entry.alive = false;
          const d = entry.disposer;
          entry.resource = null;
          entry.disposer = null;
          if (d) disposers.push(d);
        }
      }
    }
    let hasErr = false;
    let firstErr;
    for (const d of disposers) {
      try {
        d();
      } catch (err) {
        if (!hasErr) {
          hasErr = true;
          firstErr = err;
        }
      }
    }
    if (hasErr) {
      throw firstErr;
    }
  }

  disposeRevision(revision, { uncommittedOnly = false } = {}) {
    this.disposeWhere(
      (item) => item.ownerRevision === revision && (!uncommittedOnly || !item.committed)
    );
  }

  disposeAll() {
    this.callbacks.clear();
    this.callbackMeta.clear();
    const disposers = [];
    for (const entry of Array.from(this.slots.values()).reverse()) {
      if (entry.alive) {
        entry.alive = false;
        const d = entry.disposer;
        entry.resource = null;
        entry.disposer = null;
        if (d) disposers.push(d);
      }
    }
    this.slots.clear();
    let hasErr = false;
    let firstErr;
    for (const d of disposers) {
      try {
        d();
      } catch (err) {
        if (!hasErr) {
          hasErr = true;
          firstErr = err;
        }
      }
    }
    if (hasErr) {
      throw firstErr;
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
    this.currentRevision = 1;
    this.handles = new GenerationHandleTable(instanceId, this.currentRevision);
    this.committedState = null;
  }

  bumpRevision() {
    this.currentRevision += 1;
    this.handles.currentRevision = this.currentRevision;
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

  _rollbackRevision(revision) {
    this.handles.disposeRevision(revision, { uncommittedOnly: true });
  }

  _rollbackRevisionPreservingPrimaryError(revision, primaryErr) {
    try {
      this._rollbackRevision(revision);
    } catch (cleanupErr) {
      if (primaryErr && typeof primaryErr === "object") {
        primaryErr.cleanupError = cleanupErr;
      }
    }
  }

  async runSuspendableCall(expectedRevision, abortSignal, loaderOrKernelFn, fallbackConfig = null) {
    if (abortSignal?.aborted) {
      this._rollbackRevision(expectedRevision);
      return Err("cancelled_before_start");
    }
    if (expectedRevision !== this.currentRevision) {
      this._rollbackRevision(expectedRevision);
      return Err("stale_revision_suppressed");
    }
    try {
      const val = await this.handles.withRevisionScope(expectedRevision, () => loaderOrKernelFn());
      if (abortSignal?.aborted) {
        this._rollbackRevision(expectedRevision);
        return Err("cancelled_during_load");
      }
      if (expectedRevision !== this.currentRevision) {
        this._rollbackRevision(expectedRevision);
        return Err("stale_revision_suppressed");
      }
      this.handles.commitRevision(expectedRevision);
      this.committedState = val;
      return Ok(val);
    } catch (err) {
      if (abortSignal?.aborted) {
        this._rollbackRevision(expectedRevision);
        return Err("cancelled_during_load");
      }
      if (fallbackConfig) {
        if (!fallbackConfig.verifiedSemanticEquivalent) {
          const trap = new KovaTrapError("unverified_js_fallback_forbidden");
          this._rollbackRevisionPreservingPrimaryError(expectedRevision, trap);
          throw trap;
        }
        if (expectedRevision !== this.currentRevision) {
          this._rollbackRevision(expectedRevision);
          return Err("stale_revision_suppressed");
        }
        this._rollbackRevision(expectedRevision);
        try {
          const fbVal = await this.handles.withRevisionScope(expectedRevision, () =>
            fallbackConfig.runJsFallback()
          );
          if (abortSignal?.aborted) {
            this._rollbackRevision(expectedRevision);
            return Err("cancelled_during_load");
          }
          if (expectedRevision !== this.currentRevision) {
            this._rollbackRevision(expectedRevision);
            return Err("stale_revision_suppressed");
          }
          this.handles.commitRevision(expectedRevision);
          this.committedState = fbVal;
          return Ok(fbVal);
        } catch (fbErr) {
          if (abortSignal?.aborted) {
            this._rollbackRevision(expectedRevision);
            return Err("cancelled_during_load");
          }
          const mappedFbErr =
            fbErr instanceof WebAssembly.RuntimeError
              ? new KovaTrapError("wasm_unreachable_trap", fbErr.message)
              : fbErr;
          this._rollbackRevisionPreservingPrimaryError(expectedRevision, mappedFbErr);
          throw mappedFbErr;
        }
      }
      const mappedErr =
        err instanceof WebAssembly.RuntimeError
          ? new KovaTrapError("wasm_unreachable_trap", err.message)
          : err;
      this._rollbackRevisionPreservingPrimaryError(expectedRevision, mappedErr);
      throw mappedErr;
    }
  }
}
