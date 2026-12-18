// Typed JS/Wasm ABI & Resource Ownership Bridge (KOV-698 / Web C4).
// Reuses runtime/wasm/loader/keel-wasm-host.mjs while keeping DOM/UI state single-authority in JS.
// Handles exact BigInt i64/u64, UTF-8, Bytes, nested Option/Result, memory.grow reentry,
// scoped borrow invalidation, transfer detachment, (instanceId, slot, generation) handles,
// callback deregistration, partial-init cleanup, and revision-fenced commits.

import { layout, bindHost } from "./keel-wasm-host.mjs";
import { KovaTrapError, Ok, Err, Some, None } from "../../web/esm_runtime.mjs";

const UTF8_ENC = new TextEncoder();
const UTF8_DEC = new TextDecoder("utf-8", { fatal: true });

// Module-global monotonic counters prevent distinct GenerationHandleTable instances
// (including across revisions of the same instanceId) from ever emitting identical
// (instanceId, slot, generation) triples or colliding callback IDs.
let nextHandleGeneration = 1;
let nextCallbackId = 1;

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
    const generation = nextHandleGeneration++;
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
    if (!handle || handle.instanceId !== this.instanceId) {
      throw new KovaTrapError("stale_or_disposed_handle");
    }
    const entry = this.slots.get(handle.slot);
    if (!entry || !entry.alive || entry.generation !== handle.generation) {
      throw new KovaTrapError("stale_or_disposed_handle");
    }
    entry.alive = false;
    this.slots.delete(handle.slot);
    const d = entry.disposer;
    entry.resource = null;
    entry.disposer = null;
    if (d) d();
  }

  registerCallback(fn) {
    const id = nextCallbackId++;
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
    if (this.slots.size === 0) return;
    const entries = Array.from(this.slots.values()).reverse();
    this.slots.clear();
    let firstErr = null;
    for (const e of entries) {
      if (e.alive) {
        e.alive = false;
        const d = e.disposer;
        e.resource = null;
        e.disposer = null;
        if (d) {
          try {
            d();
          } catch (err) {
            if (!firstErr) firstErr = err;
          }
        }
      }
    }
    if (firstErr) throw firstErr;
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
  const rawPtr = allocFn(len);
  if (
    typeof rawPtr !== "number" ||
    !Number.isSafeInteger(rawPtr) ||
    rawPtr <= 0 ||
    rawPtr > 0xffffffff
  ) {
    throw new KovaTrapError("wasm_allocation_failed");
  }
  const ptr = rawPtr >>> 0;
  // Re-acquire fresh view AFTER allocFn in case allocFn triggered memory.grow!
  const memByteLength = wasmMemory.buffer.byteLength;
  if (ptr > memByteLength || len > memByteLength - ptr) {
    throw new KovaTrapError("wasm_allocation_failed");
  }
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
    this.instanceId = instanceId >>> 0;
    this.currentRevision = 1;
    this._revisions = new Map();
    const initialScope = this._createRevisionScope(this.currentRevision);
    this.handles = initialScope.handles;
    this.committedState = null;
  }

  _createRevisionScope(revision) {
    const scope = {
      revision,
      handles: new GenerationHandleTable(this.instanceId),
      activeCalls: new Set(),
      retainedCallTables: new Set(),
      succeededCalls: 0,
      disposed: false,
    };
    this._revisions.set(revision, scope);
    return scope;
  }

  _disposeRevisionScope(scope) {
    if (!scope || scope.disposed) return;
    scope.disposed = true;
    if (scope.revision !== this.currentRevision) {
      this._revisions.delete(scope.revision);
    }
    let firstErr = null;
    const retained = Array.from(scope.retainedCallTables).reverse();
    scope.retainedCallTables.clear();
    for (const table of retained) {
      try {
        table.disposeAll();
      } catch (err) {
        if (!firstErr) firstErr = err;
      }
    }
    try {
      scope.handles.disposeAll();
    } catch (err) {
      if (!firstErr) firstErr = err;
    }
    if (firstErr) throw firstErr;
  }

  bumpRevision() {
    const prevScope = this._revisions.get(this.currentRevision);
    this.currentRevision += 1;
    const nextScope = this._createRevisionScope(this.currentRevision);
    this.handles = nextScope.handles;
    if (prevScope && prevScope.activeCalls.size === 0) {
      this._disposeRevisionScope(prevScope);
    }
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
    // Capture revision ownership before awaiting so exception/cancel paths never
    // re-read and dispose a newer revision's handle table.
    const ownerScope = this._revisions.get(expectedRevision) ?? null;
    const callHandles = new GenerationHandleTable(this.instanceId);
    const callToken = Symbol("suspendable_call");

    const cleanupCall = () => {
      callHandles.disposeAll();
      if (!ownerScope) return;
      ownerScope.activeCalls.delete(callToken);
      if (ownerScope.revision !== this.currentRevision) {
        if (ownerScope.activeCalls.size === 0) {
          this._disposeRevisionScope(ownerScope);
        }
      } else if (ownerScope.activeCalls.size === 0 && ownerScope.succeededCalls === 0) {
        ownerScope.handles.disposeAll();
      }
    };

    const commitSuccess = (val) => {
      if (ownerScope) {
        ownerScope.activeCalls.delete(callToken);
        ownerScope.succeededCalls += 1;
        if (callHandles.slots.size > 0 || callHandles.callbacks.size > 0) {
          ownerScope.retainedCallTables.add(callHandles);
        }
      }
      this.committedState = val;
      return Ok(val);
    };

    if (abortSignal?.aborted) {
      cleanupCall();
      return Err("cancelled_before_start");
    }

    if (ownerScope) {
      ownerScope.activeCalls.add(callToken);
    }

    let settled = false;
    try {
      const val = await loaderOrKernelFn(callHandles);
      if (abortSignal?.aborted) {
        settled = true;
        cleanupCall();
        return Err("cancelled_during_load");
      }
      if (expectedRevision !== this.currentRevision) {
        settled = true;
        cleanupCall();
        return Err("stale_revision_suppressed");
      }
      settled = true;
      return commitSuccess(val);
    } catch (err) {
      if (abortSignal?.aborted) {
        settled = true;
        cleanupCall();
        return Err("cancelled_during_load");
      }
      if (fallbackConfig) {
        if (!fallbackConfig.verifiedSemanticEquivalent) {
          settled = true;
          cleanupCall();
          throw new KovaTrapError("unverified_js_fallback_forbidden");
        }
        try {
          const fbVal = await fallbackConfig.runJsFallback(callHandles);
          if (abortSignal?.aborted) {
            settled = true;
            cleanupCall();
            return Err("cancelled_during_load");
          }
          if (expectedRevision !== this.currentRevision) {
            settled = true;
            cleanupCall();
            return Err("stale_revision_suppressed");
          }
          settled = true;
          return commitSuccess(fbVal);
        } catch (fbErr) {
          settled = true;
          cleanupCall();
          if (abortSignal?.aborted) {
            return Err("cancelled_during_load");
          }
          if (fbErr instanceof WebAssembly.RuntimeError) {
            throw new KovaTrapError("wasm_unreachable_trap", fbErr.message);
          }
          throw fbErr;
        }
      }
      settled = true;
      cleanupCall();
      if (err instanceof WebAssembly.RuntimeError) {
        throw new KovaTrapError("wasm_unreachable_trap", err.message);
      }
      throw err;
    } finally {
      if (!settled && ownerScope) {
        ownerScope.activeCalls.delete(callToken);
      }
    }
  }
}
