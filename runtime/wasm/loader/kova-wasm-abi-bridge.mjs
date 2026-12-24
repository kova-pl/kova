// Typed JS/Wasm ABI & Resource Ownership Bridge (KOV-698 / KOV-1701 / Web C4).
// Reuses runtime/wasm/loader/keel-wasm-host.mjs while keeping DOM/UI state single-authority in JS.
// Handles exact BigInt i64/u64, UTF-8, Bytes, nested Option/Result, memory.grow reentry,
// scoped borrow invalidation, transfer detachment, (instanceId, slot, generation) handles,
// callback deregistration, per-call revision-scoped partial-init cleanup, disposer error isolation,
// and revision-fenced commits.

import { layout, bindHost } from "./keel-wasm-host.mjs";
import { KovaTrapError, Ok, Err, Some, None } from "../../web/esm_runtime.mjs";

const UTF8_ENC = new TextEncoder();
const UTF8_DEC = new TextDecoder("utf-8", { fatal: true });

export { layout, bindHost };

let nextHandleTableId = 1;

function combinePrimaryAndCleanupError(primaryErr, cleanupErr) {
  const primaryMsg =
    primaryErr && typeof primaryErr === "object" && "message" in primaryErr
      ? String(primaryErr.message)
      : String(primaryErr);
  const cleanupMsg =
    cleanupErr && typeof cleanupErr === "object" && "message" in cleanupErr
      ? String(cleanupErr.message)
      : String(cleanupErr);
  const combined = new AggregateError(
    [primaryErr, cleanupErr],
    `${primaryMsg} (cleanup also failed: ${cleanupMsg})`,
    { cause: primaryErr }
  );
  combined.primaryError = primaryErr;
  combined.cleanupError = cleanupErr;
  if (primaryErr && typeof primaryErr === "object" && "trapCode" in primaryErr) {
    combined.trapCode = primaryErr.trapCode;
  }
  return combined;
}

export class HandleScope {
  constructor(table, revision, scopeId) {
    this._table = table;
    this.revision = revision;
    this.scopeId = scopeId;
    this._disposed = false;
    this._committed = false;
    this.handles = this;
    this._table._activeScopes.add(this);
  }

  _assertActive() {
    if (this._disposed) {
      throw new KovaTrapError("disposed_call_scope");
    }
  }

  insertOwned(resource, disposer = null) {
    this._assertActive();
    return this._table._insertOwnedWithScope(
      resource,
      disposer,
      this.revision,
      this.scopeId,
      this._committed
    );
  }

  allocate(resource, disposer = null) {
    return this.insertOwned(resource, disposer);
  }

  registerCallback(fn) {
    this._assertActive();
    return this._table._registerCallbackWithScope(
      fn,
      this.revision,
      this.scopeId,
      this._committed
    );
  }

  resolve(handle) {
    this._assertActive();
    return this._table.resolve(handle);
  }

  dispose(handle) {
    this._assertActive();
    return this._table.dispose(handle);
  }

  unregisterCallback(id) {
    return this._table.unregisterCallback(id);
  }

  invokeCallback(id, ...args) {
    this._assertActive();
    return this._table.invokeCallback(id, ...args);
  }

  commit() {
    if (this._disposed || this._committed) return;
    this._committed = true;
    this._table.commitScope(this.scopeId);
    this._table._activeScopes.delete(this);
    this._table._flushPendingRevisionIfIdle(this.revision);
  }

  rollback() {
    if (this._disposed) return;
    this._disposed = true;
    let hasPrimaryErr = false;
    let primaryErr;
    try {
      this._table.disposeScope(this.scopeId, { uncommittedOnly: true });
    } catch (err) {
      hasPrimaryErr = true;
      primaryErr = err;
    }
    this._table._activeScopes.delete(this);
    let hasFlushErr = false;
    let flushErr;
    try {
      this._table._flushPendingRevisionIfIdle(this.revision);
    } catch (err) {
      hasFlushErr = true;
      flushErr = err;
    }
    if (hasPrimaryErr && hasFlushErr) {
      throw combinePrimaryAndCleanupError(primaryErr, flushErr);
    }
    if (hasPrimaryErr) {
      throw primaryErr;
    }
    if (hasFlushErr) {
      throw flushErr;
    }
  }
}

export class GenerationHandleTable {
  constructor(instanceId, initialRevision = 0) {
    this.instanceId = instanceId >>> 0;
    this.tableId = nextHandleTableId++;
    this.slots = new Map();
    this.callbacks = new Map();
    this.callbackMeta = new Map();
    this.nextSlot = 1;
    this.nextScopeId = 1;
    this.currentRevision = initialRevision;
    this._activeScopes = new Set();
    this._pendingDisposeRevisions = new Set();
    this._syncScopeStack = [];
  }

  _flushPendingRevisionIfIdle(revision) {
    if (
      this._pendingDisposeRevisions.has(revision) &&
      ![...this._activeScopes].some((scope) => scope.revision === revision)
    ) {
      this._pendingDisposeRevisions.delete(revision);
      this.disposeRevision(revision, { uncommittedOnly: false });
    }
  }

  createScope(revision = this.currentRevision) {
    const scopeId = this.nextScopeId++;
    return new HandleScope(this, revision, scopeId);
  }

  _currentSyncScope() {
    if (this._syncScopeStack.length === 0) return null;
    const scope = this._syncScopeStack[this._syncScopeStack.length - 1];
    if (!scope || scope._disposed || scope.revision !== this.currentRevision) {
      return null;
    }
    return scope;
  }

  withSyncScope(scope, fn) {
    this._syncScopeStack.push(scope);
    try {
      return fn();
    } finally {
      this._syncScopeStack.pop();
    }
  }

  adoptUnscopedForRevision(revision, scopeId) {
    for (const entry of this.slots.values()) {
      if (
        entry.alive &&
        !entry.committed &&
        entry.ownerRevision === revision &&
        entry.ownerScope === null
      ) {
        entry.ownerScope = scopeId;
      }
    }
    for (const [id, meta] of this.callbackMeta.entries()) {
      if (
        this.callbacks.has(id) &&
        !meta.committed &&
        meta.ownerRevision === revision &&
        meta.ownerScope === null
      ) {
        meta.ownerScope = scopeId;
      }
    }
  }

  _insertOwnedWithScope(resource, disposer, ownerRevision, ownerScope, committed = false) {
    const slot = this.nextSlot++;
    const prevGen = this.slots.get(slot)?.generation ?? 0;
    const generation = (prevGen + 1) >>> 0;
    this.slots.set(slot, {
      alive: true,
      generation,
      resource,
      disposer,
      ownerRevision,
      ownerScope,
      committed,
    });
    return Object.freeze({
      instanceId: this.instanceId,
      tableId: this.tableId,
      revision: ownerRevision,
      slot,
      generation,
    });
  }

  insertOwned(resource, disposer = null, ownerRevision = undefined) {
    if (ownerRevision instanceof HandleScope) {
      return ownerRevision.insertOwned(resource, disposer);
    }
    if (ownerRevision !== undefined) {
      return this._insertOwnedWithScope(resource, disposer, ownerRevision, null, false);
    }
    const syncScope = this._currentSyncScope();
    if (syncScope) {
      return this._insertOwnedWithScope(
        resource,
        disposer,
        syncScope.revision,
        syncScope.scopeId,
        syncScope._committed
      );
    }
    return this._insertOwnedWithScope(resource, disposer, this.currentRevision, null, false);
  }

  allocate(resource, disposer = null, ownerRevision = undefined) {
    return this.insertOwned(resource, disposer, ownerRevision);
  }

  resolve(handle) {
    if (!handle || handle.instanceId !== this.instanceId) {
      throw new KovaTrapError("invalid_handle_instance");
    }
    if (handle.tableId !== this.tableId || handle.revision !== this.currentRevision) {
      throw new KovaTrapError("stale_or_disposed_handle");
    }
    const entry = this.slots.get(handle.slot);
    if (!entry || !entry.alive || entry.generation !== handle.generation) {
      throw new KovaTrapError("stale_or_disposed_handle");
    }
    return entry.resource;
  }

  dispose(handle) {
    const entry = this.slots.get(handle?.slot);
    if (
      !entry ||
      !entry.alive ||
      entry.generation !== handle.generation ||
      handle.instanceId !== this.instanceId ||
      handle.tableId !== this.tableId ||
      handle.revision !== this.currentRevision
    ) {
      throw new KovaTrapError("stale_or_disposed_handle");
    }
    entry.alive = false;
    const d = entry.disposer;
    entry.resource = null;
    entry.disposer = null;
    this.slots.delete(handle.slot);
    if (d) d();
  }

  _registerCallbackWithScope(fn, ownerRevision, ownerScope, committed = false) {
    const id = this.nextSlot++;
    this.callbacks.set(id, fn);
    this.callbackMeta.set(id, {
      ownerRevision,
      ownerScope,
      committed,
    });
    return id;
  }

  registerCallback(fn, ownerRevision = undefined) {
    if (ownerRevision instanceof HandleScope) {
      return ownerRevision.registerCallback(fn);
    }
    if (ownerRevision !== undefined) {
      return this._registerCallbackWithScope(fn, ownerRevision, null, false);
    }
    const syncScope = this._currentSyncScope();
    if (syncScope) {
      return this._registerCallbackWithScope(
        fn,
        syncScope.revision,
        syncScope.scopeId,
        syncScope._committed
      );
    }
    return this._registerCallbackWithScope(fn, this.currentRevision, null, false);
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

  commitScope(scopeId) {
    for (const entry of this.slots.values()) {
      if (entry.alive && entry.ownerScope === scopeId) {
        entry.committed = true;
      }
    }
    for (const [id, meta] of this.callbackMeta.entries()) {
      if (this.callbacks.has(id) && meta.ownerScope === scopeId) {
        meta.committed = true;
      }
    }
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

  disposeScope(scopeId, { uncommittedOnly = true } = {}) {
    this.disposeWhere(
      (item) => item.ownerScope === scopeId && (!uncommittedOnly || !item.committed)
    );
  }

  disposeRevision(revision, { uncommittedOnly = false } = {}) {
    this.disposeWhere(
      (item) => item.ownerRevision === revision && (!uncommittedOnly || !item.committed)
    );
  }

  disposeAll() {
    this._pendingDisposeRevisions.clear();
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
  const memByteLength = wasmMemory.buffer.byteLength;
  if (ptr > memByteLength || len > memByteLength - ptr) {
    throw new KovaTrapError("wasm_allocation_failed");
  }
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
    const previousRevision = this.currentRevision;
    this.currentRevision += 1;
    this.handles.currentRevision = this.currentRevision;
    if ([...this.handles._activeScopes].some((scope) => scope.revision === previousRevision)) {
      this.handles._pendingDisposeRevisions.add(previousRevision);
    } else {
      this.handles.disposeRevision(previousRevision, { uncommittedOnly: false });
    }
    return this.currentRevision;
  }

  createCallScope(revision = this.currentRevision) {
    return this.handles.createScope(revision);
  }

  withBorrowedSlice(memory, ptr, len, consumer) {
    const view = new ScopedBorrowView(memory, ptr, len);
    try {
      return consumer(view);
    } finally {
      view._invalidate();
    }
  }

  _mapWasmError(err) {
    return err instanceof WebAssembly.RuntimeError
      ? new KovaTrapError("wasm_unreachable_trap", err.message)
      : err;
  }

  _rollbackScopePreservingPrimaryError(scope, primaryErr) {
    let cleanupErr;
    let hasCleanupErr = false;
    try {
      scope.rollback();
    } catch (err) {
      hasCleanupErr = true;
      cleanupErr = err;
    }
    if (hasCleanupErr) {
      throw combinePrimaryAndCleanupError(primaryErr, cleanupErr);
    }
  }

  async runSuspendableCall(expectedRevision, abortSignal, loaderOrKernelFn, fallbackConfig = null) {
    const primaryScope = this.handles.createScope(expectedRevision);

    if (abortSignal?.aborted) {
      primaryScope.rollback();
      return Err("cancelled_before_start");
    }
    this.handles.adoptUnscopedForRevision(expectedRevision, primaryScope.scopeId);
    if (expectedRevision !== this.currentRevision) {
      primaryScope.rollback();
      return Err("stale_revision_suppressed");
    }

    let primarySucceeded = false;
    let primaryVal;
    let primaryErr;
    try {
      primaryVal = await this.handles.withSyncScope(primaryScope, () =>
        loaderOrKernelFn(primaryScope)
      );
      primarySucceeded = true;
    } catch (err) {
      primaryErr = err;
    }

    if (primarySucceeded) {
      if (abortSignal?.aborted) {
        primaryScope.rollback();
        return Err("cancelled_during_load");
      }
      if (expectedRevision !== this.currentRevision) {
        primaryScope.rollback();
        return Err("stale_revision_suppressed");
      }
      primaryScope.commit();
      this.committedState = primaryVal;
      return Ok(primaryVal);
    }

    if (abortSignal?.aborted) {
      primaryScope.rollback();
      return Err("cancelled_during_load");
    }

    if (fallbackConfig) {
      if (!fallbackConfig.verifiedSemanticEquivalent) {
        const trap = new KovaTrapError("unverified_js_fallback_forbidden");
        this._rollbackScopePreservingPrimaryError(primaryScope, trap);
        throw trap;
      }
      if (expectedRevision !== this.currentRevision) {
        primaryScope.rollback();
        return Err("stale_revision_suppressed");
      }
      const mappedPrimaryErr = this._mapWasmError(primaryErr);
      this._rollbackScopePreservingPrimaryError(primaryScope, mappedPrimaryErr);

      if (abortSignal?.aborted) {
        return Err("cancelled_during_load");
      }
      if (expectedRevision !== this.currentRevision) {
        return Err("stale_revision_suppressed");
      }

      const fallbackScope = this.handles.createScope(expectedRevision);
      let fbSucceeded = false;
      let fbVal;
      let fbErr;
      try {
        fbVal = await this.handles.withSyncScope(fallbackScope, () =>
          fallbackConfig.runJsFallback(fallbackScope)
        );
        fbSucceeded = true;
      } catch (err) {
        fbErr = err;
      }

      if (fbSucceeded) {
        if (abortSignal?.aborted) {
          fallbackScope.rollback();
          return Err("cancelled_during_load");
        }
        if (expectedRevision !== this.currentRevision) {
          fallbackScope.rollback();
          return Err("stale_revision_suppressed");
        }
        fallbackScope.commit();
        this.committedState = fbVal;
        return Ok(fbVal);
      }

      if (abortSignal?.aborted) {
        fallbackScope.rollback();
        return Err("cancelled_during_load");
      }
      const mappedFbErr = this._mapWasmError(fbErr);
      this._rollbackScopePreservingPrimaryError(fallbackScope, mappedFbErr);
      throw mappedFbErr;
    }

    const mappedErr = this._mapWasmError(primaryErr);
    this._rollbackScopePreservingPrimaryError(primaryScope, mappedErr);
    throw mappedErr;
  }
}
