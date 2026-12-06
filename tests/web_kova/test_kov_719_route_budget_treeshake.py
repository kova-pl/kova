#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0 OR MIT
"""Acceptance & fault-verification suite for KOV-719 (Web P5):
- Content SSG route carries zero framework JS; light-interactive SSR carries zero critical Wasm;
  complex SPA uses independent E1-calibrated budget (never claiming provisional 10/30/20 KiB as pre-achieved).
- Side-effect-preserving tree-shaking keeps `init`, `cleanup`, and `host_registration` intact while pruning dead pure code
  and separating Agent bridge / debug / SourceMap into on-demand sidecars (`0 B` in default production bundle).
- Post-treeshake SourceMap v3 & byte/CPU report match final emitted artifact bytes 1-to-1.
- Report pinpoints exact Kova module & source line span (`kova://workspace/...:Lstart-Lend`) causing byte/CPU deltas,
  detects duplicate SSR HTML/state payloads, and rejects unaccounted route assets (`KW_P5_UNACCOUNTED_ASSET`).
- Verified in both Node v18.20.4 and Headless Chromium 156.0.8078.73 via CDP.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import pathlib
import re
import socket
import struct
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.request

REPO_ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT / "tools" / "kova_web"))

from kova_route_size_cpu_shaker import (  # noqa: E402
    RouteBudgetReportError,
    build_route_size_cpu_report,
    resolve_generated_pos_in_sourcemap,
)

# Valid compact Wasm compute kernel for complex SPA lazy/non-critical Wasm measurement
LAZY_WASM_KERNEL = bytes([0x00, 0x61, 0x73, 0x6D, 0x01, 0x00, 0x00, 0x00, 0x01, 0x0A, 0x02, 0x60, 0x01, 0x7F, 0x01, 0x7F, 0x60, 0x00, 0x01, 0x7F, 0x02, 0x10, 0x01, 0x03, 0x65, 0x6E, 0x76, 0x06, 0x6D, 0x65, 0x6D, 0x6F, 0x72, 0x79, 0x02, 0x01, 0x01, 0x10, 0x03, 0x03, 0x02, 0x00, 0x01, 0x07, 0x1E, 0x02, 0x0D, 0x63, 0x6F, 0x6D, 0x70, 0x75, 0x74, 0x65, 0x5F, 0x73, 0x63, 0x6F, 0x72, 0x65, 0x00, 0x00, 0x0A, 0x62, 0x75, 0x6D, 0x70, 0x5F, 0x6C, 0x6F, 0x63, 0x61, 0x6C, 0x00, 0x01, 0x0A, 0x1E, 0x02, 0x07, 0x00, 0x20, 0x00, 0x41, 0x04, 0x6C, 0x0B, 0x14, 0x00, 0x41, 0x00, 0x41, 0x00, 0x28, 0x02, 0x00, 0x41, 0x01, 0x6A, 0x36, 0x02, 0x00, 0x41, 0x00, 0x28, 0x02, 0x00, 0x0B])


def _cdp_eval(ws_url: str, expression: str) -> dict:
    m = re.match(r"^ws://([^:/]+):(\d+)(/.*)$", ws_url)
    assert m is not None
    host, port, path = m.group(1), int(m.group(2)), m.group(3)
    key = base64.b64encode(os.urandom(16)).decode("ascii")
    with socket.create_connection((host, port), timeout=15.0) as sock:
        sock.sendall(
            (
                f"GET {path} HTTP/1.1\r\nHost: {host}:{port}\r\nUpgrade: websocket\r\n"
                f"Connection: Upgrade\r\nSec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n"
            ).encode("ascii")
        )
        buf = b""
        while b"\r\n\r\n" not in buf:
            buf += sock.recv(4096)

        def recv_exact(k: int) -> bytes:
            out = bytearray()
            while len(out) < k:
                c = sock.recv(k - len(out))
                if not c:
                    raise RuntimeError("CDP socket EOF")
                out.extend(c)
            return bytes(out)

        req = {
            "id": 1,
            "method": "Runtime.evaluate",
            "params": {"expression": expression, "awaitPromise": True, "returnByValue": True},
        }
        payload = json.dumps(req).encode("utf-8")
        mask = os.urandom(4)
        masked = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
        hdr = bytearray([0x81])
        if len(payload) < 126:
            hdr.append(0x80 | len(payload))
        elif len(payload) < 65536:
            hdr.append(0x80 | 126)
            hdr.extend(struct.pack("!H", len(payload)))
        else:
            hdr.append(0x80 | 127)
            hdr.extend(struct.pack("!Q", len(payload)))
        sock.sendall(bytes(hdr) + mask + masked)

        while True:
            b0, b1 = recv_exact(2)
            ln = b1 & 0x7F
            if ln == 126:
                (ln,) = struct.unpack("!H", recv_exact(2))
            elif ln == 127:
                (ln,) = struct.unpack("!Q", recv_exact(8))
            frame = recv_exact(ln)
            if (b0 & 0x0F) == 0x01:
                msg = json.loads(frame.decode("utf-8"))
                if msg.get("id") == 1:
                    return msg


class TestKov719RouteBudgetTreeshake(unittest.TestCase):
    def test_three_route_tiers_treeshake_side_effects_sourcemap_delta_and_chromium_sidecar(self) -> None:
        # 1. Pure Content SSG Route -> 0 framework JS, 0 Wasm
        ssg_report = build_route_size_cpu_report(
            route_id="/docs/intro",
            render_mode="ssg",
            e1_tier_id="content_ssg_zero_js",
            html_bytes=b"<!doctype html><main><h1>Kova Pure Content SSG</h1><p>Zero JS</p></main>",
            state_bytes=b"",
            kview_bytes=b"",
            css_bytes=b"main{max-width:720px;margin:0 auto}",
            modules=[],
            entry_symbols=[],
        )
        self.assertTrue(ssg_report["budget_verdict"]["passed"])
        self.assertEqual(ssg_report["assets"]["js"]["raw_bytes"], 0)
        self.assertEqual(ssg_report["assets"]["js"]["gzip_bytes"], 0)
        self.assertEqual(ssg_report["assets"]["wasm"]["raw_bytes"], 0)
        self.assertEqual(ssg_report["budget_calibration"]["calibrated_from_schema"], "web-e1-budgets.v1")
        self.assertFalse(ssg_report["budget_calibration"]["provisional_10_30_20_kib_claimed_as_achieved"])

        # Negative test: content_ssg_zero_js MUST fail if any framework JS leaks into initial route!
        ssg_leak = build_route_size_cpu_report(
            route_id="/docs/leaky",
            render_mode="ssg",
            e1_tier_id="content_ssg_zero_js",
            html_bytes=b"<main>Leaky</main>",
            state_bytes=b"",
            kview_bytes=b"",
            css_bytes=b"",
            modules=[
                {
                    "module_id": "ui.leak",
                    "kova_source_path": "app/leak.kova",
                    "kova_source_text": "pub fn leak_boot() -> i32 { return 1 }\n",
                    "symbols": [
                        {
                            "name": "leak_boot",
                            "line_start": 1,
                            "line_end": 1,
                            "calls": [],
                            "side_effect": "none",
                            "js_body": "export function leak_boot() { return 1; }",
                        }
                    ],
                }
            ],
            entry_symbols=["ui.leak::leak_boot"],
        )
        self.assertFalse(ssg_leak["budget_verdict"]["passed"])
        self.assertEqual(ssg_leak["budget_verdict"]["violations"][0]["code"], "KW_P5_CONTENT_ROUTE_NONZERO_JS")

        # 2. Light-Interactive SSR Route -> Tree-shakes dead code & Agent/debug bloat, preserves init/cleanup/host_registration,
        #    forbids critical Wasm, detects duplicate HTML/state payload, and aligns SourceMap v3 with final bytes!
        kova_checkout_src = "\n".join(
            [
                "// SPDX-License-Identifier: Apache-2.0 OR MIT",
                "package app.checkout",
                "pub fn register_module_init() -> void {}",
                "pub fn register_cleanup_hook() -> void {}",
                "pub fn register_host_dom_bridge() -> void {}",
                "pub fn format_total(cents: i32) -> String { return \"ok\" }",
                "pub fn on_apply_coupon(cents: i32) -> String { return format_total(cents) }",
                "pub fn unused_legacy_carousel() -> i32 { return 999 }",
                "pub fn debug_agent_dom_inspector() -> String { return \"agent\" }",
            ]
        )
        ssr_modules_v1 = [
            {
                "module_id": "app.checkout",
                "kova_source_path": "app/checkout.kova",
                "kova_source_text": kova_checkout_src,
                "symbols": [
                    {
                        "name": "register_module_init",
                        "line_start": 3,
                        "line_end": 3,
                        "calls": [],
                        "side_effect": "init",
                        "js_body": "export function register_module_init() { __kovaInitLog.push('module_init_ok'); }",
                    },
                    {
                        "name": "register_cleanup_hook",
                        "line_start": 4,
                        "line_end": 4,
                        "calls": [],
                        "side_effect": "cleanup",
                        "js_body": "export function register_cleanup_hook() { __kovaCleanupHooks.push('cleanup_ok'); }",
                    },
                    {
                        "name": "register_host_dom_bridge",
                        "line_start": 5,
                        "line_end": 5,
                        "calls": [],
                        "side_effect": "host_registration",
                        "js_body": "export function register_host_dom_bridge() { __kovaHostRegistry.push('host_dom_v1'); }",
                    },
                    {
                        "name": "format_total",
                        "line_start": 6,
                        "line_end": 6,
                        "calls": [],
                        "side_effect": "none",
                        "js_body": "export function format_total(cents) { return `¥${(cents / 100).toFixed(2)}`; }",
                    },
                    {
                        "name": "on_apply_coupon",
                        "line_start": 7,
                        "line_end": 7,
                        "calls": ["app.checkout::format_total"],
                        "side_effect": "none",
                        "js_body": "export function on_apply_coupon(cents) { return format_total(cents - 500); }",
                    },
                    {
                        "name": "unused_legacy_carousel",
                        "line_start": 8,
                        "line_end": 8,
                        "calls": [],
                        "side_effect": "none",
                        "js_body": (
                            "export function unused_legacy_carousel() { "
                            "return 'DEAD_CAROUSEL_PAYLOAD_SHOULD_BE_REMOVED_BY_TREESHAKE_1234567890'; }"
                        ),
                    },
                    {
                        "name": "debug_agent_dom_inspector",
                        "line_start": 9,
                        "line_end": 9,
                        "calls": [],
                        "side_effect": "host_registration",
                        "is_debug_or_agent": True,
                        "js_body": (
                            "export function debug_agent_dom_inspector() { "
                            "return 'AGENT_BRIDGE_DEBUG_PAYLOAD_DETACHED_TO_SIDECAR'; }"
                        ),
                    },
                ],
            }
        ]

        dup_banner = "限时早鸟特惠：满 ¥199 立减 ¥5.00 免运费配送"
        ssr_html = f"<main><h1>结算</h1><p>{dup_banner}</p><button id='coupon'>用券</button></main>".encode("utf-8")
        ssr_state = json.dumps({"promoBanner": dup_banner, "cartCents": 19900}, ensure_ascii=False).encode("utf-8")
        ssr_kview = b"KVIEW\x01\x00\x08checkout"
        ssr_css = b"main{display:grid;gap:12px}"

        ssr_report_v1 = build_route_size_cpu_report(
            route_id="/checkout",
            render_mode="ssr",
            e1_tier_id="light_interactive_ssr",
            html_bytes=ssr_html,
            state_bytes=ssr_state,
            kview_bytes=ssr_kview,
            css_bytes=ssr_css,
            modules=ssr_modules_v1,
            entry_symbols=["app.checkout::on_apply_coupon"],
            declared_disk_assets={
                "index.html": ssr_html,
                "state.json": ssr_state,
                "view.kview": ssr_kview,
                "route.css": ssr_css,
                "checkout.bundle.mjs": b"placeholder",
            },
            accounted_asset_names={"index.html", "state.json", "view.kview", "route.css", "checkout.bundle.mjs"},
        )
        self.assertTrue(ssr_report_v1["budget_verdict"]["passed"])
        self.assertEqual(ssr_report_v1["assets"]["wasm"]["raw_bytes"], 0)
        self.assertGreater(ssr_report_v1["assets"]["js"]["brotli_bytes"], 0)
        self.assertGreater(ssr_report_v1["duplicate_payload"]["duplicate_raw_bytes"], 0)
        self.assertEqual(ssr_report_v1["duplicate_payload"]["findings"][0]["state_path"], "$.promoBanner")

        emitted_js = ssr_report_v1["treeshake"]["emitted_js"]
        self.assertNotIn("unused_legacy_carousel", emitted_js)
        self.assertNotIn("debug_agent_dom_inspector", emitted_js)
        self.assertIn("on_apply_coupon", emitted_js)
        self.assertIn("register_module_init", emitted_js)
        self.assertIn("register_cleanup_hook", emitted_js)
        self.assertIn("register_host_dom_bridge", emitted_js)

        # Verify CPU execution ran init / cleanup / host registrations intact!
        js_cpu_info = ssr_report_v1["cpu_breakdown"]["by_bundle"]["js_initial"]
        self.assertEqual(js_cpu_info["init_log"], ["module_init_ok"])
        self.assertEqual(js_cpu_info["host_registry"], ["host_dom_v1"])
        self.assertEqual(js_cpu_info["cleanup_count"], 1)
        for cpu_key in ("parse_ms", "compile_ms", "instantiate_ms", "init_ms"):
            self.assertIn(cpu_key, ssr_report_v1["cpu_breakdown"]["initial_total_ms"])

        # Verify SourceMap v3 matches final emitted bytes & maps generated `on_apply_coupon` line -> `app/checkout.kova:7`!
        smap = ssr_report_v1["treeshake"]["sourcemap"]
        self.assertEqual(smap["emittedRawBytes"], ssr_report_v1["assets"]["js"]["raw_bytes"])
        self.assertEqual(smap["emittedSha256"], hashlib.sha256(emitted_js.encode("utf-8")).hexdigest())
        gen_lines = emitted_js.splitlines()
        coupon_gen_line_1based = next(i + 1 for i, ln in enumerate(gen_lines) if "function on_apply_coupon" in ln)
        resolved = resolve_generated_pos_in_sourcemap(smap, coupon_gen_line_1based, 0)
        self.assertEqual(resolved["source"], "kova://workspace/app/checkout.kova")
        self.assertEqual(resolved["kova_line_1based"], 7)
        self.assertEqual(resolved["symbol"], "on_apply_coupon")

        # 3. Incremental Byte/CPU Attribution Delta: add heavier tax formatter in v2 & verify exact Kova source span pinpointed!
        ssr_modules_v2 = json.loads(json.dumps(ssr_modules_v1))
        ssr_modules_v2[0]["symbols"].append(
            {
                "name": "compute_cross_border_tax_table",
                "line_start": 28,
                "line_end": 41,
                "calls": [],
                "side_effect": "none",
                "js_body": (
                    "export function compute_cross_border_tax_table(cents) {\n"
                    "  const brackets = [0.07, 0.09, 0.13, 0.17, 0.21];\n"
                    "  return brackets.reduce((acc, r) => acc + Math.round(cents * r), 0);\n"
                    "}"
                ),
            }
        )
        ssr_modules_v2[0]["symbols"][4]["calls"].append("app.checkout::compute_cross_border_tax_table")
        ssr_report_v2 = build_route_size_cpu_report(
            route_id="/checkout",
            render_mode="ssr",
            e1_tier_id="light_interactive_ssr",
            html_bytes=ssr_html,
            state_bytes=ssr_state,
            kview_bytes=ssr_kview,
            css_bytes=ssr_css,
            modules=ssr_modules_v2,
            entry_symbols=["app.checkout::on_apply_coupon"],
            baseline_report=ssr_report_v1,
        )
        self.assertEqual(len(ssr_report_v2["delta_attribution"]), 1)
        top_delta = ssr_report_v2["delta_attribution"][0]
        self.assertEqual(top_delta["fq_name"], "app.checkout::compute_cross_border_tax_table")
        self.assertEqual(top_delta["span"], "kova://workspace/app/checkout.kova:L28-L41")
        self.assertGreater(top_delta["delta_raw_bytes"], 100)

        # 4. Complex SPA Workbench Route (independent calibrated budget + lazy Wasm CPU breakdown) & Uncounted Asset Rejection
        spa_report = build_route_size_cpu_report(
            route_id="/studio/workbench",
            render_mode="spa",
            e1_tier_id="complex_spa_workbench",
            html_bytes=b"<!doctype html><div id='kova-spa-root'></div>",
            state_bytes=b"{}",
            kview_bytes=b"KVIEW\x01\x00\x06studio",
            css_bytes=b"#kova-spa-root{height:100vh}",
            modules=ssr_modules_v2,
            entry_symbols=["app.checkout::on_apply_coupon"],
            lazy_wasm_bytes=LAZY_WASM_KERNEL,
        )
        self.assertTrue(spa_report["budget_verdict"]["passed"])
        self.assertEqual(spa_report["budget_calibration"]["tier_limits"]["max_initial_js_gzip_bytes"], 49152)
        self.assertIn("wasm_lazy", spa_report["cpu_breakdown"]["by_bundle"])

        with self.assertRaises(RouteBudgetReportError) as ctx_uncounted:
            build_route_size_cpu_report(
                route_id="/checkout",
                render_mode="ssr",
                e1_tier_id="light_interactive_ssr",
                html_bytes=ssr_html,
                state_bytes=ssr_state,
                kview_bytes=ssr_kview,
                css_bytes=ssr_css,
                modules=ssr_modules_v1,
                entry_symbols=["app.checkout::on_apply_coupon"],
                declared_disk_assets={"index.html": ssr_html, "mystery_untracked.wasm": LAZY_WASM_KERNEL},
                accounted_asset_names={"index.html"},
            )
        self.assertEqual(ctx_uncounted.exception.code, "KW_P5_UNACCOUNTED_ASSET")

        # 5. Real Headless Chromium 156 execution: run post-shake production bundle (`0 B` initial diag overhead)
        #    and attach `diag_runtime_sidecar.mjs` on demand!
        sidecar_src = (REPO_ROOT / "std" / "web" / "diag_runtime_sidecar.mjs").read_text(encoding="utf-8")
        sidecar_b64 = base64.b64encode(sidecar_src.encode("utf-8")).decode("ascii")
        shaken_b64 = base64.b64encode(emitted_js.encode("utf-8")).decode("ascii")

        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with tempfile.TemporaryDirectory(prefix="kov719-chrome-") as tmp:
            with socket.socket() as s_dbg:
                s_dbg.bind(("127.0.0.1", 0))
                dbg_port = s_dbg.getsockname()[1]

            chrome = subprocess.Popen(
                [
                    "chromium",
                    "--headless=new",
                    "--no-sandbox",
                    "--disable-gpu",
                    "--disable-dev-shm-usage",
                    "--no-first-run",
                    "--disable-background-networking",
                    f"--user-data-dir={tmp}/prof",
                    f"--remote-debugging-port={dbg_port}",
                    "about:blank",
                ],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            try:
                ws_url = None
                for _ in range(50):
                    try:
                        targets = json.loads(
                            opener.open(f"http://127.0.0.1:{dbg_port}/json/list", timeout=1.0).read().decode("utf-8")
                        )
                        for t in targets:
                            if t.get("type") == "page":
                                ws_url = t["webSocketDebuggerUrl"]
                                break
                        if ws_url:
                            break
                    except Exception:
                        pass
                    time.sleep(0.05)
                self.assertIsNotNone(ws_url)

                eval_js = f"""(async () => {{
                  globalThis.__kovaInitLog = [];
                  globalThis.__kovaHostRegistry = [];
                  globalThis.__kovaCleanupHooks = [];

                  const bundleUrl = URL.createObjectURL(new Blob(
                    [new TextDecoder().decode(Uint8Array.from(atob({json.dumps(shaken_b64)}), c => c.charCodeAt(0)))],
                    {{ type: "text/javascript" }}
                  ));
                  const sidecarCode = new TextDecoder().decode(Uint8Array.from(atob({json.dumps(sidecar_b64)}), c => c.charCodeAt(0)));
                  const sidecarUrl = URL.createObjectURL(new Blob([sidecarCode], {{ type: "text/javascript" }}));

                  const prodMod = await import(bundleUrl);
                  prodMod.__kovaRunRetainedInits();
                  const couponOut = prodMod.on_apply_coupon(19900);

                  const {{ createProductionDiagStub }} = await import(sidecarUrl);
                  const stub = createProductionDiagStub({{
                    loadSidecar: () => import(sidecarUrl),
                  }});
                  const attachedBefore = stub.isAttached();
                  const overheadBefore = stub.getInitialOverheadBytes();

                  const session = await stub.enableDiagnostics({{
                    buildId: "bld-kov719",
                    debugId: {json.dumps(ssr_report_v1["treeshake"]["debug_id"])},
                    detachedSourceMap: {json.dumps(smap)},
                  }});
                  const bridge = session.attachAgentBridge("kova-cdp-agent-v1");
                  const snap = bridge.emitInspectionSnapshot("/checkout", {{ couponOut }});
                  const frame = session.resolveGeneratedFrame({coupon_gen_line_1based}, 0);

                  return {{
                    couponOut,
                    initLog: globalThis.__kovaInitLog,
                    hostRegistry: globalThis.__kovaHostRegistry,
                    cleanupCount: globalThis.__kovaCleanupHooks.length,
                    attachedBefore,
                    overheadBefore,
                    attachedAfter: stub.isAttached(),
                    snapRoute: snap.routeId,
                    frameResolved: frame.resolved,
                    frameDebugId: frame.debugId,
                  }};
                }})()"""

                cdp_res = _cdp_eval(ws_url, eval_js)
                if "exceptionDetails" in cdp_res.get("result", {}):
                    raise AssertionError(cdp_res["result"]["exceptionDetails"])
                bval = cdp_res["result"]["result"]["value"]
                self.assertEqual(bval["couponOut"], "¥194.00")
                self.assertEqual(bval["initLog"], ["module_init_ok"])
                self.assertEqual(bval["hostRegistry"], ["host_dom_v1"])
                self.assertEqual(bval["cleanupCount"], 1)
                self.assertFalse(bval["attachedBefore"])
                self.assertEqual(bval["overheadBefore"], 0)
                self.assertTrue(bval["attachedAfter"])
                self.assertEqual(bval["snapRoute"], "/checkout")
                self.assertTrue(bval["frameResolved"])
                self.assertEqual(bval["frameDebugId"], ssr_report_v1["treeshake"]["debug_id"])
            finally:
                chrome.terminate()
                try:
                    chrome.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    chrome.kill()


if __name__ == "__main__":
    unittest.main()
