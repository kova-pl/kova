// SPDX-License-Identifier: Apache-2.0 OR MIT
// Detached On-Demand Diagnostic Runtime, SourceMap Resolver & Agent Bridge Sidecar (KOV-719 / Web P5).
// Separated from default production first-screen bundles so normal users pay 0 bytes for Agent/debug tooling,
// while supporting explicit dynamic attachment (`enableDiagnostics`) in browser or Node sessions.

export const DIAG_SIDECAR_SCHEMA = "kova-diag-sidecar.v1";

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
    return {
      resolved: true,
      debugId: detachedSourceMap.debugId || debugId,
      file: detachedSourceMap.file,
      sources: detachedSourceMap.sources,
      queriedPos: { line1Based, col0Based },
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
