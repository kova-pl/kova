#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0 OR MIT
"""Route-level byte/CPU explainable report, side-effect-safe ESM/Wasm tree-shaker,
duplicate-payload detector, post-shake ECMA-426 SourceMap v3 emitter, and Web E1 budget calibrator (KOV-719 / Web P5).
"""

from __future__ import annotations

import base64
from collections import deque
import gzip
import hashlib
import json
import pathlib
import subprocess
import sys
from typing import Any

REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT / "tools" / "kova_web"))

from kova_sourcemap_dts_explain import encode_vlq, resolve_generated_pos_in_sourcemap  # noqa: E402

ASSET_CATEGORIES = ("html", "state", "kview", "css", "js", "wasm")
PRESERVED_SIDE_EFFECTS = {"init", "cleanup", "host_registration"}


class RouteBudgetReportError(Exception):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"[{code}] {message}")
        self.code = code


def load_calibrated_e1_budgets(budgets_path: pathlib.Path | None = None) -> dict[str, Any]:
    target = budgets_path or (REPO_ROOT / "benchmarks" / "web_e1" / "budgets.v1.json")
    raw = target.read_bytes()
    parsed = json.loads(raw.decode("utf-8"))
    return {
        "schema_version": parsed["schema_version"],
        "source_path": "benchmarks/web_e1/budgets.v1.json",
        "source_sha256": hashlib.sha256(raw).hexdigest(),
        "provisional_10_30_20_kib_claimed_as_achieved": False,
        "tiers": parsed["tiers"],
    }


def _compute_brotli_and_cpu_via_node(
    assets_for_brotli: dict[str, bytes],
    js_bundles_for_cpu: list[dict[str, str]],
    wasm_bundles_for_cpu: list[dict[str, bytes]],
) -> dict[str, Any]:
    payload = {
        "assets": {k: list(v) for k, v in assets_for_brotli.items()},
        "jsBundles": js_bundles_for_cpu,
        "wasmBundles": [{"id": w["id"], "bytes": list(w["bytes"])} for w in wasm_bundles_for_cpu],
    }
    node_code = """
import zlib from "node:zlib";
import vm from "node:vm";
import fs from "node:fs";

const input = JSON.parse(fs.readFileSync(0, "utf8"));
const brotliSizes = {};
for (const [k, arr] of Object.entries(input.assets)) {
  const buf = Buffer.from(arr);
  if (buf.length === 0) {
    brotliSizes[k] = 0;
  } else {
    const br = zlib.brotliCompressSync(buf, {
      params: { [zlib.constants.BROTLI_PARAM_QUALITY]: 11 }
    });
    brotliSizes[k] = br.length;
  }
}

const cpuByBundle = {};
for (const jb of input.jsBundles) {
  const ctx = vm.createContext({
    __kovaInitLog: [],
    __kovaHostRegistry: [],
    __kovaCleanupHooks: [],
    console,
  });
  const tParse0 = performance.now();
  const module = new vm.SourceTextModule(jb.code, { context: ctx, identifier: jb.id });
  const parseMs = performance.now() - tParse0;

  const tComp0 = performance.now();
  const cachedData = module.createCachedData();
  const compileMs = performance.now() - tComp0;

  const tInst0 = performance.now();
  await module.link(specifier => { throw new Error(`Unbundled import ${specifier} in ${jb.id}`); });
  await module.evaluate();
  const instantiateMs = performance.now() - tInst0;

  const tInit0 = performance.now();
  if (typeof module.namespace.__kovaRunRetainedInits === "function") {
    await module.namespace.__kovaRunRetainedInits();
  }
  const initMs = performance.now() - tInit0;

  cpuByBundle[jb.id] = {
    parse_ms: Number(parseMs.toFixed(4)),
    compile_ms: Number(compileMs.toFixed(4)),
    instantiate_ms: Number(instantiateMs.toFixed(4)),
    init_ms: Number(initMs.toFixed(4)),
    v8_code_cache_bytes: cachedData.length,
    init_log: ctx.__kovaInitLog,
    host_registry: ctx.__kovaHostRegistry,
    cleanup_count: ctx.__kovaCleanupHooks.length,
  };
}

for (const wb of input.wasmBundles) {
  const u8 = new Uint8Array(wb.bytes);
  const tParse0 = performance.now();
  const valid = WebAssembly.validate(u8);
  const parseMs = performance.now() - tParse0;
  if (!valid) throw new Error(`Invalid Wasm in ${wb.id}`);

  const tComp0 = performance.now();
  const mod = await WebAssembly.compile(u8);
  const compileMs = performance.now() - tComp0;

  const mem = new WebAssembly.Memory({ initial: 1, maximum: 16 });
  const tInst0 = performance.now();
  const inst = await WebAssembly.instantiate(mod, { env: { memory: mem } });
  const instantiateMs = performance.now() - tInst0;

  const tInit0 = performance.now();
  if (typeof inst.exports.__kova_wasm_init === "function") {
    inst.exports.__kova_wasm_init();
  }
  const initMs = performance.now() - tInit0;

  cpuByBundle[wb.id] = {
    parse_ms: Number(parseMs.toFixed(4)),
    compile_ms: Number(compileMs.toFixed(4)),
    instantiate_ms: Number(instantiateMs.toFixed(4)),
    init_ms: Number(initMs.toFixed(4)),
    wasm_exports: Object.keys(inst.exports),
  };
}

process.stdout.write(JSON.stringify({ brotliSizes, cpuByBundle }));
"""
    proc = subprocess.run(
        ["node", "--experimental-vm-modules", "--input-type=module", "-e", node_code],
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        check=True,
        timeout=120,
    )
    return json.loads(proc.stdout)


def _byte_metrics(raw: bytes, brotli_len: int, header_framing_bytes: int = 128) -> dict[str, int]:
    if len(raw) == 0:
        return {"raw_bytes": 0, "gzip_bytes": 0, "brotli_bytes": 0, "transfer_bytes": 0}
    gz = len(gzip.compress(raw, compresslevel=9, mtime=0))
    best_wire = min(gz, brotli_len) if brotli_len > 0 else gz
    return {
        "raw_bytes": len(raw),
        "gzip_bytes": gz,
        "brotli_bytes": brotli_len,
        "transfer_bytes": best_wire + header_framing_bytes,
    }


def treeshake_route_modules(
    *,
    route_id: str,
    entry_symbols: list[str],
    modules: list[dict[str, Any]],
    diag_policy: str = "prod_on_demand_sidecar",
    sourcemap_policy: str = "linked_public",
) -> dict[str, Any]:
    """Performs dependency-reason graph traversal + side-effect-safe dead-symbol elimination,
    detaches Agent/debug symbols into sidecar, and emits post-shake ESM + matching ECMA-426 SourceMap v3.
    """
    if diag_policy not in {"prod_on_demand_sidecar", "staging_detached_debug_id", "dev_inline_diag"}:
        raise RouteBudgetReportError("KW_P5_INVALID_DIAG_POLICY", f"unknown diag_policy '{diag_policy}'")
    if sourcemap_policy not in {"linked_public", "private_detached", "inline_dev"}:
        raise RouteBudgetReportError("KW_P5_INVALID_SOURCEMAP_POLICY", f"unknown sourcemap policy '{sourcemap_policy}'")

    sym_table: dict[str, dict[str, Any]] = {}
    for mod in modules:
        mod_id = mod["module_id"]
        src_path = mod["kova_source_path"]
        for sym in mod["symbols"]:
            fq = f"{mod_id}::{sym['name']}"
            if fq in sym_table:
                raise RouteBudgetReportError("KW_P5_DUPLICATE_SYMBOL", f"duplicate symbol '{fq}'")
            sym_table[fq] = {
                **sym,
                "fq_name": fq,
                "module_id": mod_id,
                "kova_source_path": src_path,
            }

    reasons: dict[str, list[str]] = {}
    queue: deque[str] = deque()

    # 1. Seed from route entry handlers
    for root_sym in entry_symbols:
        if root_sym not in sym_table:
            raise RouteBudgetReportError("KW_P5_UNKNOWN_ENTRY_SYMBOL", f"missing route entry symbol '{root_sym}'")
        s_info = sym_table[root_sym]
        if s_info.get("is_debug_or_agent", False) and diag_policy != "dev_inline_diag":
            raise RouteBudgetReportError("KW_P5_DEBUG_ENTRY", f"route entry '{root_sym}' requires diagnostics")
        reasons[root_sym] = [f"route:{route_id} -> entry:{root_sym}"]
        queue.append(root_sym)

    # 2. Seed declared side-effect symbols (`init`, `cleanup`, `host_registration`) unless debug-only
    for fq, s_info in sorted(sym_table.items()):
        se = s_info.get("side_effect", "none")
        if se in PRESERVED_SIDE_EFFECTS:
            if s_info.get("is_debug_or_agent", False) and diag_policy != "dev_inline_diag":
                continue
            if fq not in reasons:
                reasons[fq] = [f"side_effect:{se}@{s_info['kova_source_path']}:L{s_info['line_start']}"]
                queue.append(fq)

    # 3. Transitive call-graph traversal recording human-readable reason chains
    while queue:
        cur = queue.popleft()
        cur_chain = reasons[cur][0]
        for callee in sym_table[cur].get("calls", []):
            if callee not in sym_table:
                raise RouteBudgetReportError("KW_P5_DANGLING_CALLEE", f"symbol '{cur}' calls missing '{callee}'")
            callee_info = sym_table[callee]
            if callee_info.get("is_debug_or_agent", False) and diag_policy != "dev_inline_diag":
                raise RouteBudgetReportError("KW_P5_DEBUG_DEPENDENCY", f"'{cur}' requires detached symbol '{callee}'")
            if callee not in reasons:
                reasons[callee] = [f"{cur_chain} -> {callee}"]
                queue.append(callee)

    # 4. Emit post-treeshake ESM + detached diagnostic sidecar + post-shake SourceMap v3!
    emitted_lines: list[str] = [
        "// SPDX-License-Identifier: Apache-2.0 OR MIT",
        f"// Tree-shaken Kova Web bundle for route {route_id}",
    ]
    line_anchors: list[tuple[int, int, int, int] | None] = [None, None]  # (src_idx, line0, col0, name_idx)

    sources_list: list[str] = []
    sources_content: list[str] = []
    src_index_map: dict[str, int] = {}
    names_list: list[str] = []
    name_index_map: dict[str, int] = {}

    retained_symbols: list[dict[str, Any]] = []
    eliminated_symbols: list[dict[str, Any]] = []
    detached_sidecar_symbols: list[dict[str, Any]] = []
    retained_init_calls: list[str] = []
    module_attributions: list[dict[str, Any]] = []

    for mod in modules:
        mod_id = mod["module_id"]
        src_path = mod["kova_source_path"]
        kova_src_text = mod.get("kova_source_text", "")
        if src_path not in src_index_map:
            src_index_map[src_path] = len(sources_list)
            sources_list.append(src_path)
            sources_content.append(kova_src_text)
        s_idx = src_index_map[src_path]

        mod_retained_bytes = 0
        mod_spans = []
        for sym in mod["symbols"]:
            fq = f"{mod_id}::{sym['name']}"
            is_dbg = bool(sym.get("is_debug_or_agent", False))
            if fq in reasons:
                if sym["name"] in name_index_map:
                    raise RouteBudgetReportError("KW_P5_DUPLICATE_BUNDLE_BINDING", f"duplicate bundle binding for '{fq}'")
                n_idx = len(names_list)
                name_index_map[sym["name"]] = n_idx
                names_list.append(sym["name"])

                js_lines = sym["js_body"].strip("\n").splitlines()
                sym_bytes = sum(len((ln + "\n").encode("utf-8")) for ln in js_lines)
                mod_retained_bytes += sym_bytes
                span_ref = f"kova://workspace/{src_path}:L{sym['line_start']}-L{sym['line_end']}"
                mod_spans.append(
                    {
                        "symbol": sym["name"],
                        "span": span_ref,
                        "side_effect": sym.get("side_effect", "none"),
                        "retained_raw_bytes": sym_bytes,
                        "reason_chain": reasons[fq][0],
                    }
                )
                for idx_l, jl in enumerate(js_lines):
                    emitted_lines.append(jl)
                    if idx_l == 0:
                        line_anchors.append((s_idx, max(0, sym["line_start"] - 1), 0, n_idx))
                    else:
                        line_anchors.append(None)

                if sym.get("side_effect") in PRESERVED_SIDE_EFFECTS:
                    retained_init_calls.append(f"{sym['name']}();")

                retained_symbols.append(
                    {
                        "fq_name": fq,
                        "symbol": sym["name"],
                        "module_id": mod_id,
                        "span": span_ref,
                        "side_effect": sym.get("side_effect", "none"),
                        "reason": reasons[fq][0],
                        "raw_bytes": sym_bytes,
                    }
                )
            elif is_dbg:
                detached_sidecar_symbols.append(
                    {
                        "fq_name": fq,
                        "symbol": sym["name"],
                        "span": f"kova://workspace/{src_path}:L{sym['line_start']}-L{sym['line_end']}",
                        "policy": diag_policy,
                    }
                )
            else:
                eliminated_symbols.append(
                    {
                        "fq_name": fq,
                        "symbol": sym["name"],
                        "span": f"kova://workspace/{src_path}:L{sym['line_start']}-L{sym['line_end']}",
                        "reason": "unreachable_pure_symbol",
                    }
                )

        if mod_spans:
            module_attributions.append(
                {
                    "module_id": mod_id,
                    "kova_source_path": src_path,
                    "retained_raw_bytes": mod_retained_bytes,
                    "symbols": mod_spans,
                }
            )

    if retained_init_calls and retained_symbols:
        emitted_lines.append(f"export function __kovaRunRetainedInits() {{ {' '.join(retained_init_calls)} }}")
        line_anchors.append(None)

    if not retained_symbols:
        emitted_js = ""
        smap = None
        debug_id = None
    else:
        body_without_footer = "\n".join(emitted_lines) + "\n"
        debug_id = "kova-dbg-" + hashlib.sha256(body_without_footer.encode("utf-8")).hexdigest()[:16]

        prev_src = 0
        prev_line = 0
        prev_col = 0
        prev_name = 0
        vlq_lines: list[str] = []
        for anchor in line_anchors:
            if anchor is None:
                vlq_lines.append("")
            else:
                si, ol, oc, ni = anchor
                seg = (
                    encode_vlq(0)
                    + encode_vlq(si - prev_src)
                    + encode_vlq(ol - prev_line)
                    + encode_vlq(oc - prev_col)
                    + encode_vlq(ni - prev_name)
                )
                prev_src, prev_line, prev_col, prev_name = si, ol, oc, ni
                vlq_lines.append(seg)

        bundle_file = f"{route_id.strip('/').replace('/', '_') or 'index'}.bundle.mjs"
        if sourcemap_policy == "linked_public":
            emitted_js = body_without_footer + f"//# sourceMappingURL={bundle_file}.map\n"
            vlq_lines.append("")
        elif sourcemap_policy == "private_detached":
            emitted_js = body_without_footer + f"//# debugId={debug_id}\n"
            vlq_lines.append("")
        else:
            emitted_js = body_without_footer

        smap = {
            "version": 3,
            "file": bundle_file,
            "sourceRoot": "kova://workspace/",
            "sources": sources_list,
            "sourcesContent": sources_content if sourcemap_policy != "private_detached" else [],
            "names": names_list,
            "mappings": ";".join(vlq_lines),
            "debugId": debug_id,
            "emittedSha256": hashlib.sha256(emitted_js.encode("utf-8")).hexdigest(),
            "emittedRawBytes": len(emitted_js.encode("utf-8")),
        }
        if sourcemap_policy == "inline_dev":
            inline_map = {key: value for key, value in smap.items() if not key.startswith("emitted")}
            data = base64.b64encode(json.dumps(inline_map).encode("utf-8")).decode("ascii")
            emitted_js += f"//# sourceMappingURL=data:application/json;base64,{data}\n"
            smap["emittedSha256"] = hashlib.sha256(emitted_js.encode("utf-8")).hexdigest()
            smap["emittedRawBytes"] = len(emitted_js.encode("utf-8"))

    sidecar_js = "\n".join(
        ["// Detached on-demand diagnostic sidecar payload"]
        + [
            s["js_body"].strip("\n")
            for m in modules
            for s in m["symbols"]
            if s.get("is_debug_or_agent", False)
        ]
    ) + "\n"

    return {
        "emitted_js": emitted_js,
        "sourcemap": smap,
        "debug_id": debug_id,
        "detached_sidecar_js": sidecar_js if detached_sidecar_symbols else "",
        "retained_symbols": retained_symbols,
        "eliminated_symbols": eliminated_symbols,
        "detached_sidecar_symbols": detached_sidecar_symbols,
        "module_attributions": module_attributions,
    }


def detect_duplicate_payloads(html_text: str, state_json_text: str, kview_bytes: bytes, js_text: str) -> dict[str, Any]:
    """Finds string/JSON literals >= 16 bytes serialized redundantly across SSR HTML, state JSON, .kview, or JS."""
    duplicates: list[dict[str, Any]] = []
    duplicate_bytes = 0
    if state_json_text.strip():
        try:
            parsed_state = json.loads(state_json_text)
        except json.JSONDecodeError:
            parsed_state = {}

        def walk_values(prefix: str, val: Any) -> None:
            nonlocal duplicate_bytes
            if isinstance(val, str) and len(val.encode("utf-8")) >= 16:
                present_in = ["state"]
                if val in html_text:
                    present_in.append("html")
                if val.encode("utf-8") in kview_bytes:
                    present_in.append("kview")
                if val in js_text:
                    present_in.append("js")
                if len(present_in) > 1:
                    b_len = len(val.encode("utf-8")) * (len(present_in) - 1)
                    duplicate_bytes += b_len
                    duplicates.append(
                        {
                            "state_path": prefix,
                            "sample": val[:48],
                            "duplicated_across": present_in,
                            "redundant_raw_bytes": b_len,
                        }
                    )
            elif isinstance(val, dict):
                for k, v in val.items():
                    walk_values(f"{prefix}.{k}" if prefix else k, v)
            elif isinstance(val, list):
                for idx, v in enumerate(val):
                    walk_values(f"{prefix}[{idx}]", v)

        walk_values("$", parsed_state)

    return {"duplicate_raw_bytes": duplicate_bytes, "findings": duplicates}


def build_route_size_cpu_report(
    *,
    route_id: str,
    render_mode: str,
    e1_tier_id: str,
    html_bytes: bytes,
    state_bytes: bytes,
    kview_bytes: bytes,
    css_bytes: bytes,
    modules: list[dict[str, Any]],
    entry_symbols: list[str],
    critical_wasm_bytes: bytes = b"",
    lazy_wasm_bytes: bytes = b"",
    declared_disk_assets: dict[str, bytes] | None = None,
    accounted_asset_names: set[str] | None = None,
    diag_policy: str = "prod_on_demand_sidecar",
    sourcemap_policy: str = "linked_public",
    baseline_report: dict[str, Any] | None = None,
) -> dict[str, Any]:
    if render_mode not in {"ssg", "ssr", "spa"}:
        raise RouteBudgetReportError("KW_P5_INVALID_RENDER_MODE", f"unsupported render_mode '{render_mode}'")

    # Verify zero unaccounted assets when disk directory manifest is supplied
    if declared_disk_assets is not None and accounted_asset_names is not None:
        uncounted = sorted(set(declared_disk_assets.keys()) - set(accounted_asset_names))
        if uncounted:
            raise RouteBudgetReportError(
                "KW_P5_UNACCOUNTED_ASSET",
                f"route '{route_id}' has unaccounted assets: {', '.join(uncounted)}",
            )

    calibrated = load_calibrated_e1_budgets()
    tier_cfg = calibrated["tiers"].get(e1_tier_id)
    if tier_cfg is None:
        raise RouteBudgetReportError("KW_P5_UNKNOWN_E1_TIER", f"unknown E1 budget tier '{e1_tier_id}'")

    shaken = treeshake_route_modules(
        route_id=route_id,
        entry_symbols=entry_symbols,
        modules=modules,
        diag_policy=diag_policy,
        sourcemap_policy=sourcemap_policy,
    )
    js_bytes = shaken["emitted_js"].encode("utf-8")
    sidecar_bytes = shaken["detached_sidecar_js"].encode("utf-8")

    assets_map: dict[str, bytes] = {
        "html": html_bytes,
        "state": state_bytes,
        "kview": kview_bytes,
        "css": css_bytes,
        "js": js_bytes,
        "wasm_critical": critical_wasm_bytes,
        "wasm_lazy": lazy_wasm_bytes,
        "diag_sidecar_on_demand": sidecar_bytes,
    }
    js_cpu_inputs = [{"id": "js_initial", "code": shaken["emitted_js"]}] if js_bytes else []
    wasm_cpu_inputs = []
    if critical_wasm_bytes:
        wasm_cpu_inputs.append({"id": "wasm_critical", "bytes": critical_wasm_bytes})
    if lazy_wasm_bytes:
        wasm_cpu_inputs.append({"id": "wasm_lazy", "bytes": lazy_wasm_bytes})

    node_meas = _compute_brotli_and_cpu_via_node(assets_map, js_cpu_inputs, wasm_cpu_inputs)
    br = node_meas["brotliSizes"]
    cpu_by = node_meas["cpuByBundle"]

    asset_breakdown = {
        "html": _byte_metrics(html_bytes, br["html"]),
        "state": _byte_metrics(state_bytes, br["state"]),
        "kview": _byte_metrics(kview_bytes, br["kview"]),
        "css": _byte_metrics(css_bytes, br["css"]),
        "js": _byte_metrics(js_bytes, br["js"]),
        "wasm": _byte_metrics(critical_wasm_bytes, br["wasm_critical"]),
        "wasm_lazy_non_initial": _byte_metrics(lazy_wasm_bytes, br["wasm_lazy"]),
        "diag_sidecar_on_demand_non_initial": _byte_metrics(sidecar_bytes, br["diag_sidecar_on_demand"]),
    }

    initial_keys = ("html", "state", "kview", "css", "js", "wasm")
    initial_totals = {
        metric: sum(asset_breakdown[k][metric] for k in initial_keys)
        for metric in ("raw_bytes", "gzip_bytes", "brotli_bytes", "transfer_bytes")
    }

    zero_cpu = {"parse_ms": 0.0, "compile_ms": 0.0, "instantiate_ms": 0.0, "init_ms": 0.0}
    js_cpu = cpu_by.get("js_initial", zero_cpu)
    wasm_crit_cpu = cpu_by.get("wasm_critical", zero_cpu)
    initial_cpu = {
        phase: round(js_cpu[phase] + wasm_crit_cpu[phase], 4)
        for phase in ("parse_ms", "compile_ms", "instantiate_ms", "init_ms")
    }

    dup_report = detect_duplicate_payloads(
        html_bytes.decode("utf-8", errors="replace"),
        state_bytes.decode("utf-8", errors="replace"),
        kview_bytes,
        shaken["emitted_js"],
    )

    # Budget gate checks calibrated from Web E1
    violations: list[dict[str, str]] = []
    if e1_tier_id == "content_ssg_zero_js" and asset_breakdown["js"]["raw_bytes"] > 0:
        violations.append(
            {"code": "KW_P5_CONTENT_ROUTE_NONZERO_JS", "detail": "SSG content route must have 0 framework JS bytes"}
        )
    if e1_tier_id in {"content_ssg_zero_js", "light_interactive_ssr"} and asset_breakdown["wasm"]["raw_bytes"] > 0:
        violations.append(
            {
                "code": "KW_P5_CRITICAL_WASM_FORBIDDEN",
                "detail": f"tier '{e1_tier_id}' forbids critical first-screen Wasm bytes",
            }
        )
    if asset_breakdown["js"]["gzip_bytes"] > tier_cfg["max_initial_js_gzip_bytes"]:
        violations.append(
            {
                "code": "KW_P5_INITIAL_JS_OVER_E1_BUDGET",
                "detail": (
                    f"initial JS {asset_breakdown['js']['gzip_bytes']}B gzip > "
                    f"E1 '{e1_tier_id}' cap {tier_cfg['max_initial_js_gzip_bytes']}B"
                ),
            }
        )
    max_html_css = tier_cfg.get("max_initial_html_css_gzip_bytes")
    html_css_gz = asset_breakdown["html"]["gzip_bytes"] + asset_breakdown["css"]["gzip_bytes"]
    if max_html_css is not None and html_css_gz > max_html_css:
        violations.append(
            {
                "code": "KW_P5_HTML_CSS_OVER_E1_BUDGET",
                "detail": f"initial HTML+CSS {html_css_gz}B gzip > E1 cap {max_html_css}B",
            }
        )
    max_lazy_wasm = tier_cfg.get("max_lazy_wasm_gzip_bytes")
    lazy_wasm_gz = asset_breakdown["wasm_lazy_non_initial"]["gzip_bytes"]
    if max_lazy_wasm is not None and lazy_wasm_gz > max_lazy_wasm:
        violations.append(
            {
                "code": "KW_P5_LAZY_WASM_OVER_E1_BUDGET",
                "detail": f"lazy Wasm {lazy_wasm_gz}B gzip > E1 cap {max_lazy_wasm}B",
            }
        )

    # Differential module / source-span delta attribution when compared against a baseline report
    delta_attribution: list[dict[str, Any]] = []
    if baseline_report is not None:
        base_syms = {s["fq_name"]: s for s in baseline_report["treeshake"]["retained_symbols"]}
        for cur_s in shaken["retained_symbols"]:
            prev_s = base_syms.pop(cur_s["fq_name"], None)
            delta_b = cur_s["raw_bytes"] - (prev_s["raw_bytes"] if prev_s else 0)
            if delta_b != 0:
                delta_attribution.append(
                    {
                        "fq_name": cur_s["fq_name"],
                        "module_id": cur_s["module_id"],
                        "span": cur_s["span"],
                        "delta_raw_bytes": delta_b,
                        "reason": cur_s["reason"],
                    }
                )
        for prev_s in base_syms.values():
            delta_attribution.append(
                {
                    "fq_name": prev_s["fq_name"],
                    "module_id": prev_s["module_id"],
                    "span": prev_s["span"],
                    "delta_raw_bytes": -prev_s["raw_bytes"],
                    "reason": "symbol_no_longer_retained",
                }
            )
        delta_attribution.sort(key=lambda item: (-abs(item["delta_raw_bytes"]), item["fq_name"]))

    return {
        "schema_version": "kova-web-route-budget-report.v1",
        "route_id": route_id,
        "render_mode": render_mode,
        "budget_calibration": {
            "calibrated_from_schema": calibrated["schema_version"],
            "calibrated_from_path": calibrated["source_path"],
            "calibrated_from_sha256": calibrated["source_sha256"],
            "tier_id": e1_tier_id,
            "tier_limits": tier_cfg,
            "provisional_10_30_20_kib_claimed_as_achieved": False,
        },
        "diag_separation_policy": diag_policy,
        "assets": asset_breakdown,
        "initial_totals": initial_totals,
        "duplicate_payload": dup_report,
        "cpu_breakdown": {
            "initial_total_ms": initial_cpu,
            "by_bundle": cpu_by,
        },
        "treeshake": {
            "emitted_js": shaken["emitted_js"],
            "sourcemap": shaken["sourcemap"],
            "debug_id": shaken["debug_id"],
            "detached_sidecar_js": shaken["detached_sidecar_js"],
            "retained_symbols": shaken["retained_symbols"],
            "eliminated_symbols": shaken["eliminated_symbols"],
            "detached_sidecar_symbols": shaken["detached_sidecar_symbols"],
            "module_attributions": shaken["module_attributions"],
        },
        "delta_attribution": delta_attribution,
        "budget_verdict": {
            "passed": len(violations) == 0,
            "violations": violations,
        },
    }


__all__ = [
    "RouteBudgetReportError",
    "build_route_size_cpu_report",
    "detect_duplicate_payloads",
    "load_calibrated_e1_budgets",
    "resolve_generated_pos_in_sourcemap",
    "treeshake_route_modules",
]
