// Kova Web C3 structured async scope, Exit Protocol, SingleWriter guard, and
// standard Web host capability shims (fetch/AbortSignal/timer/encoding/random/WebCrypto).
// Deterministic cleanup runs in LIFO order on scope exit — NEVER via FinalizationRegistry!

import { KovaTrapError, Ok, Err, mvsClone } from "./esm_runtime.mjs";

export class KovaCancelError extends Error {
  constructor(kind = "CancelledAbort", reason = "cancelled") {
    super(`${kind}: ${reason}`);
    this.name = "KovaCancelError";
    this.exitKind = kind; // "CancelledAbort" | "TimeoutExpired"
  }
}

export class KovaHostRejectError extends Error {
  constructor(causeMessage) {
    super(`HostRejected: ${causeMessage}`);
    this.name = "KovaHostRejectError";
    this.exitKind = "HostRejected";
  }
}

export class SingleWriterBox {
  constructor(initialValue) {
    this._value = mvsClone(initialValue);
    this._lockedByScope = null;
  }

  readSnapshot() {
    return mvsClone(this._value);
  }

  async withMut(scope, asyncMutator) {
    scope.ensureAlive();
    if (this._lockedByScope !== null) {
      throw new KovaTrapError("single_writer_conflict", "concurrent mutable activation across suspend point");
    }
    this._lockedByScope = scope.scopeId;
    try {
      const draft = mvsClone(this._value);
      const nextVal = await asyncMutator(draft);
      // Late-result guard: if scope was cancelled or disposed while suspended, NEVER commit!
      if (!scope.isAlive()) {
        scope.suppressedLateWrites += 1;
        throw new KovaCancelError(scope.abortKind || "CancelledAbort", "late write suppressed on disposed scope");
      }
      this._value = mvsClone(nextVal);
      return mvsClone(this._value);
    } finally {
      if (this._lockedByScope === scope.scopeId) {
        this._lockedByScope = null;
      }
    }
  }
}

let NEXT_SCOPE_ID = 1;

export class AsyncExitScope {
  constructor({ parentSignal = null, timeoutMs = 0 } = {}) {
    this.scopeId = NEXT_SCOPE_ID++;
    this.controller = new AbortController();
    this.cleanups = [];
    this.disposed = false;
    this.abortKind = null;
    this.suppressedLateWrites = 0;
    this._timerId = null;

    if (parentSignal) {
      if (parentSignal.aborted) {
        this.cancel("CancelledAbort", "parent_already_aborted");
      } else {
        const onParentAbort = () => this.cancel("CancelledAbort", "parent_aborted");
        parentSignal.addEventListener("abort", onParentAbort, { once: true });
        this.cleanups.push({
          onNormal: true,
          onErr: true,
          onCancel: true,
          run: () => parentSignal.removeEventListener("abort", onParentAbort),
        });
      }
    }

    if (timeoutMs > 0) {
      this._timerId = setTimeout(() => {
        this.cancel("TimeoutExpired", `exceeded_${timeoutMs}ms`);
      }, timeoutMs);
    }
  }

  get signal() {
    return this.controller.signal;
  }

  isAlive() {
    return !this.disposed && !this.controller.signal.aborted;
  }

  ensureAlive() {
    if (!this.isAlive()) {
      throw new KovaCancelError(this.abortKind || "CancelledAbort", "scope_not_alive");
    }
  }

  defer(fn) {
    this.ensureAlive();
    this.cleanups.push({ onNormal: true, onErr: true, onCancel: true, run: fn });
  }

  errdefer(fn) {
    this.ensureAlive();
    this.cleanups.push({ onNormal: false, onErr: true, onCancel: true, run: fn });
  }

  cancel(kind = "CancelledAbort", reason = "explicit_cancel") {
    if (!this.abortKind) {
      this.abortKind = kind;
    }
    if (!this.controller.signal.aborted) {
      this.controller.abort(reason);
    }
  }

  _drainCleanups(exitKind) {
    if (this.disposed) return;
    this.disposed = true;
    if (this._timerId !== null) {
      clearTimeout(this._timerId);
      this._timerId = null;
    }
    const isNorm = exitKind === "NormalOk";
    const isCancel = exitKind === "CancelledAbort" || exitKind === "TimeoutExpired";
    while (this.cleanups.length > 0) {
      const item = this.cleanups.pop();
      if ((isNorm && item.onNormal) || (isCancel && item.onCancel) || (!isNorm && !isCancel && item.onErr)) {
        item.run();
      }
    }
  }
}

export async function runStructuredAsync(options, taskFn) {
  const scope = new AsyncExitScope(options);
  let exitKind = "NormalOk";
  try {
    scope.ensureAlive();
    const out = await taskFn(scope);
    if (!scope.isAlive()) {
      exitKind = scope.abortKind || "CancelledAbort";
      return { exitKind, value: null, suppressedLateWrites: scope.suppressedLateWrites };
    }
    if (out && typeof out === "object" && out.$tag === "Err") {
      exitKind = "ResultErr";
      return { exitKind, result: out, suppressedLateWrites: scope.suppressedLateWrites };
    }
    exitKind = "NormalOk";
    return {
      exitKind,
      result: out && out.$tag === "Ok" ? out : Ok(out),
      suppressedLateWrites: scope.suppressedLateWrites,
    };
  } catch (err) {
    if (err instanceof KovaTrapError) {
      exitKind = "TrapAbort";
      return { exitKind, trapCode: err.trapCode, message: err.message, suppressedLateWrites: scope.suppressedLateWrites };
    }
    if (err instanceof KovaCancelError || scope.abortKind) {
      exitKind = scope.abortKind || err.exitKind || "CancelledAbort";
      return { exitKind, message: err.message, suppressedLateWrites: scope.suppressedLateWrites };
    }
    exitKind = "HostRejected";
    return { exitKind, message: String(err && err.message ? err.message : err), suppressedLateWrites: scope.suppressedLateWrites };
  } finally {
    scope._drainCleanups(exitKind);
  }
}

export const webHostCaps = {
  sleepMs(scope, ms) {
    scope.ensureAlive();
    return new Promise((resolve, reject) => {
      const timer = setTimeout(() => {
        scope.signal.removeEventListener("abort", onAbort);
        if (!scope.isAlive()) {
          reject(new KovaCancelError(scope.abortKind || "CancelledAbort", "aborted_after_sleep"));
          return;
        }
        resolve(Ok(true));
      }, Number(ms));
      const onAbort = () => {
        clearTimeout(timer);
        reject(new KovaCancelError(scope.abortKind || "CancelledAbort", "sleep_aborted"));
      };
      scope.signal.addEventListener("abort", onAbort, { once: true });
    });
  },

  async fetchText(scope, url, fetchImpl = globalThis.fetch) {
    scope.ensureAlive();
    try {
      const resp = await fetchImpl(url, { signal: scope.signal });
      if (!resp.ok) return Err(`http_${resp.status}`);
      const text = await resp.text();
      scope.ensureAlive();
      return Ok(text);
    } catch (err) {
      if (!scope.isAlive()) {
        throw new KovaCancelError(scope.abortKind || "CancelledAbort", "fetch_aborted");
      }
      throw new KovaHostRejectError(err && err.message ? err.message : String(err));
    }
  },

  randomBytesBounded(byteCount) {
    const n = Number(byteCount);
    if (n < 0 || n > 4096) throw new KovaTrapError("random_quota_exceeded");
    const out = new Uint8Array(n);
    globalThis.crypto.getRandomValues(out);
    return out;
  },

  async sha256Hex(inputText) {
    const data = new TextEncoder().encode(String(inputText));
    const digest = await globalThis.crypto.subtle.digest("SHA-256", data);
    return Array.from(new Uint8Array(digest))
      .map((b) => b.toString(16).padStart(2, "0"))
      .join("");
  },
};
