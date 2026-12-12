// SPDX-License-Identifier: Apache-2.0 OR MIT
// Detached On-Demand Diagnostic Runtime, SourceMap Resolver & Agent Bridge Sidecar (KOV-719 / Web P5).
// Separated from default production first-screen bundles so normal users pay 0 bytes for Agent/debug tooling,
// while supporting explicit dynamic attachment (`enableDiagnostics`) in browser or Node sessions.

export const DIAG_SIDECAR_SCHEMA = "kova-diag-sidecar.v1";
const VLQ_DIGITS = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/";

function decodeSegment(segment) {
  const values = [];
  let value = 0;
  let factor = 1;
  for (const char of segment) {
    const digit = VLQ_DIGITS.indexOf(char);
    if (digit < 0) return null;
    value += (digit & 31) * factor;
    if (!Number.isSafeInteger(value)) return null;
    if (digit & 32) {
      factor *= 32;
    } else {
      values.push((value % 2 ? -1 : 1) * Math.floor(value / 2));
      value = 0;
      factor = 1;
    }
  }
  return factor === 1 && [1, 4, 5].includes(values.length) ? values : null;
}

export function createProductionDiagStub({ loadSidecar } = {}) {
  let attachedSidecar = null;
  let inflight = null;

  return {
    isAttached: () => attachedSidecar !== null,
    getInitialOverheadBytes: () => 0,
    async enableDiagnostics(options = {}) {
      if (attachedSidecar) return attachedSidecar;
      if (inflight) return inflight;
      const loader = options.loadSidecar || loadSidecar;
      if (typeof loader !== "function") {
        throw new Error("[KW_P5_SIDECAR_LOADER_MISSING] explicit sidecar loader required to attach diagnostics");
      }
      inflight = (async () => {
        const mod = await loader();
        attachedSidecar = mod.createDiagSidecarSession(options);
        return attachedSidecar;
      })().finally(() => {
        inflight = null;
      });
      return inflight;
    },
  };
}

export function createDiagSidecarSession({ buildId = "unknown", debugId = null, detachedSourceMap = null } = {}) {
  const agentEvents = [];
  let connectedAgent = false;

  function attachAgentBridge(channelName = "kova-cdp-agent-v1") {
    connectedAgent = true;
    agentEvents.push({ type: "agent_bridge_attached", channelName, buildId });
    return {
      channelName,
      connected: true,
      emitInspectionSnapshot(routeId, stateSummary) {
        const ev = { type: "route_snapshot", routeId, buildId, debugId, stateSummary };
        agentEvents.push(ev);
        return ev;
      },
    };
  }

  function resolveGeneratedFrame(line1Based, col0Based) {
    if (!detachedSourceMap) {
      return { resolved: false, reason: "detached_sourcemap_not_loaded", debugId };
    }
    if (debugId && detachedSourceMap.debugId && debugId !== detachedSourceMap.debugId) {
      return { resolved: false, reason: "sourcemap_debug_id_mismatch", debugId };
    }
    if (detachedSourceMap.version !== 3 || typeof detachedSourceMap.mappings !== "string" ||
        !Number.isSafeInteger(line1Based) || line1Based < 1 || !Number.isSafeInteger(col0Based) || col0Based < 0) {
      return { resolved: false, reason: "invalid_sourcemap_or_position", debugId };
    }
    const lines = detachedSourceMap.mappings.split(";");
    let sourceIndex = 0;
    let sourceLine = 0;
    let sourceCol = 0;
    let nameIndex = 0;
    let original = null;
    for (let line = 0; line < Math.min(line1Based, lines.length); line++) {
      if (!lines[line]) continue;
      let generatedCol = 0;
      for (const encoded of lines[line].split(",")) {
        const segment = decodeSegment(encoded);
        if (!segment) return { resolved: false, reason: "invalid_sourcemap_segment", debugId };
        generatedCol += segment[0];
        if (line === line1Based - 1 && generatedCol > col0Based) break;
        if (segment.length > 1) {
          sourceIndex += segment[1];
          sourceLine += segment[2];
          sourceCol += segment[3];
          if (segment.length === 5) nameIndex += segment[4];
        }
        if (line === line1Based - 1) {
          const path = segment.length > 1 ? detachedSourceMap.sources?.[sourceIndex] : null;
          original = path ? {
            source: (detachedSourceMap.sourceRoot || "") + path,
            line1Based: sourceLine + 1,
            col0Based: sourceCol,
            symbol: segment.length === 5 ? detachedSourceMap.names?.[nameIndex] : undefined,
          } : null;
        }
      }
    }
    if (!original) return { resolved: false, reason: "unmapped_generated_position", debugId };
    return {
      resolved: true,
      debugId: detachedSourceMap.debugId || debugId,
      file: detachedSourceMap.file,
      sources: detachedSourceMap.sources,
      queriedPos: { line1Based, col0Based },
      original,
    };
  }

  return {
    schema: DIAG_SIDECAR_SCHEMA,
    buildId,
    debugId,
    isAgentConnected: () => connectedAgent,
    getEvents: () => [...agentEvents],
    attachAgentBridge,
    resolveGeneratedFrame,
  };
}
