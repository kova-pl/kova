import base64
import json
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tools" / "kova_web"))
import kova_sourcemap_dts_explain as c6  # noqa: E402
from chromium_devtools import chromium_devtools, evaluate_chromium, find_chromium  # noqa: E402

SAMPLE_CHECKOUT_KOVA = """package app.checkout

pub struct OrderSummary {
    pub order_id: i64,
    pub total_cents: i64,
}

pub fn validate_coupon(code: String, amount_cents: i64) -> Result[OrderSummary, String] {
    if code == "EXPIRED" {
        trap "coupon_expired"
    }
    return Ok(OrderSummary { order_id: 9007199254740995, total_cents: amount_cents })
}

@may_suspend
pub fn fetch_quote(sku_count: i64) -> Result[i64, String] {
    return Ok(sku_count * 100)
}
"""


class TestKov700SourceMapDtsExplain(unittest.TestCase):
    def test_real_tsc_strict_on_generated_dts(self) -> None:
        dts = c6.emit_dts_for_kova_module(SAMPLE_CHECKOUT_KOVA)
        self.assertIn("readonly order_id: bigint;", dts)
        self.assertIn("Promise<KovaResult<bigint, string>>", dts)

        tsc = shutil.which("tsc")
        self.assertIsNotNone(tsc, "Install TypeScript and put tsc on PATH")

        with tempfile.TemporaryDirectory(prefix="kova-c6-tsc-") as tmp:
            tdir = pathlib.Path(tmp)
            (tdir / "checkout.d.ts").write_text(dts, encoding="utf-8")
            (tdir / "consumer_valid.ts").write_text(
                """
                import { validate_coupon, fetch_quote, OrderSummary, KovaResult } from "./checkout.js";
                export async function runStrictCheck(): Promise<bigint> {
                  const res: KovaResult<OrderSummary, string> = validate_coupon("VIP", 1999n);
                  const asyncQuote: KovaResult<bigint, string> = await fetch_quote(3n);
                  if (res.$tag === "Ok" && asyncQuote.$tag === "Ok") {
                    return res.val.order_id + asyncQuote.val;
                  }
                  return 0n;
                }
                """,
                encoding="utf-8",
            )
            (tdir / "tsconfig.json").write_text(
                json.dumps(
                    {
                        "compilerOptions": {
                            "strict": True,
                            "target": "ES2022",
                            "module": "NodeNext",
                            "moduleResolution": "NodeNext",
                            "noEmit": True,
                        },
                        "files": ["checkout.d.ts", "consumer_valid.ts"],
                    }
                ),
                encoding="utf-8",
            )
            proc_ok = subprocess.run(
                [tsc, "-p", str(tdir / "tsconfig.json")],
                capture_output=True,
                text=True,
            )
            self.assertEqual(proc_ok.returncode, 0, msg=proc_ok.stdout + proc_ok.stderr)

            # Negative check: passing JS `number` (1999) instead of `bigint` (1999n) MUST fail tsc --strict!
            (tdir / "consumer_bad.ts").write_text(
                'import { validate_coupon } from "./checkout.js";\nvalidate_coupon("VIP", 1999);\n',
                encoding="utf-8",
            )
            (tdir / "tsconfig_bad.json").write_text(
                json.dumps(
                    {
                        "compilerOptions": {
                            "strict": True,
                            "target": "ES2022",
                            "module": "NodeNext",
                            "moduleResolution": "NodeNext",
                            "noEmit": True,
                        },
                        "files": ["checkout.d.ts", "consumer_bad.ts"],
                    }
                ),
                encoding="utf-8",
            )
            proc_bad = subprocess.run([tsc, "-p", str(tdir / "tsconfig_bad.json")], capture_output=True, text=True)
            self.assertNotEqual(proc_bad.returncode, 0)
            self.assertIn("TS2345", proc_bad.stdout + proc_bad.stderr)

    def test_cross_worktree_minified_sourcemap_in_node_and_real_chromium(self) -> None:
        # Compile in two completely different worktree directories, minified!
        wt_a = c6.compile_with_sourcemap_and_minify(
            "app/checkout.kova",
            SAMPLE_CHECKOUT_KOVA,
            worktree_abs_hint="/Volumes/worktree-alpha/kova",
            sourcemap_policy="inline_dev",
            minify=True,
        )
        wt_b = c6.compile_with_sourcemap_and_minify(
            "app/checkout.kova",
            SAMPLE_CHECKOUT_KOVA,
            worktree_abs_hint="/var/lib/swarm/worktree-beta/kova",
            sourcemap_policy="inline_dev",
            minify=True,
        )
        self.assertEqual(wt_a["esm"], wt_b["esm"])
        self.assertEqual(wt_a["sourcemap"], wt_b["sourcemap"])

        # Detached private production sourcemap omits sourcesContent and sourceMappingURL
        prod = c6.compile_with_sourcemap_and_minify(
            "app/checkout.kova",
            SAMPLE_CHECKOUT_KOVA,
            sourcemap_policy="private_detached",
            minify=True,
        )
        self.assertNotIn("sourceMappingURL", prod["esm"])
        self.assertIn(f"//# debugId={prod['debug_id']}", prod["esm"])
        self.assertEqual(prod["sourcemap"]["sourcesContent"], [])

        # Verify Node `--enable-source-maps` stack trace AND real Chromium stack frame VLQ lookup on minified JS!
        with tempfile.TemporaryDirectory(prefix="kova-c6-smap-", ignore_cleanup_errors=True) as tmp:
            tdir = pathlib.Path(tmp)
            shutil.copyfile(ROOT / "runtime/web/esm_runtime.mjs", tdir / "esm_runtime.mjs")
            (tdir / "checkout.min.mjs").write_text(wt_a["esm"], encoding="utf-8")

            node_proc = subprocess.run(
                [
                    "node",
                    "--enable-source-maps",
                    "--input-type=module",
                    "-e",
                    f'import {{ validate_coupon }} from {(tdir / "checkout.min.mjs").as_uri()!r}; '
                    'try { validate_coupon("EXPIRED", 100n); } catch (e) { console.log(e.stack); }',
                ],
                check=True,
                capture_output=True,
                text=True,
            )
            # Node --enable-source-maps maps minified single-line column right back to app/checkout.kova:10!
            self.assertIn("app/checkout.kova:10", node_proc.stdout)

            # Also trigger the exact minified error inside real Headless Chromium V8, extract line:col, and resolve via SourceMap v3!
            chrome = find_chromium()
            self.assertIsNotNone(chrome, "Install Chromium or set KOVA_CHROMIUM")
            rt_b64 = base64.b64encode((tdir / "esm_runtime.mjs").read_bytes()).decode("ascii")
            browser_min = wt_a["esm"].replace('"./esm_runtime.mjs"', f'"data:text/javascript;base64,{rt_b64}"')
            mod_b64 = base64.b64encode(browser_min.encode("utf-8")).decode("ascii")

            browser_eval = (
                f'import("data:text/javascript;base64,{mod_b64}").then(m => '
                '{ try { m.validate_coupon("EXPIRED", 1n); } catch (e) { return e.stack; } })'
            )
            with chromium_devtools(chrome) as (page_ws, _):
                chrome_stack = evaluate_chromium(page_ws, browser_eval)

            m_col = re.search(r"validate_coupon.*?:(\d+):(\d+)", chrome_stack)
            self.assertIsNotNone(m_col, msg=chrome_stack)
            # Adjust column for replaced data URL length difference between "./esm_runtime.mjs" and data URI
            col_delta = len(f'"data:text/javascript;base64,{rt_b64}"') - len('"./esm_runtime.mjs"')
            orig_gen_col = int(m_col.group(2)) - 1 - col_delta
            resolved = c6.resolve_generated_pos_in_sourcemap(wt_a["sourcemap"], int(m_col.group(1)), orig_gen_col)
            self.assertEqual(resolved["source"], "kova://workspace/app/checkout.kova")
            self.assertEqual(resolved["kova_line_1based"], 10)
            self.assertEqual(resolved["symbol"], "validate_coupon")

    def test_ir_backed_explain_report_with_four_rejection_reasons_and_no_text_guessing(self) -> None:
        # Decoy comments/strings mentioning forbidden APIs must NOT confuse IR-backed explain!
        clean_first_screen = """
        package ui.header
        // Decoy comment mentioning std.fs, server.secret, and dyn Widget
        pub fn toggle_menu(open: bool) -> String {
            let note: String = "mentions std.fs and Simd128 in string literal only"
            if open { return note }
            return "closed"
        }
        """
        rej_server_secret = "package ui.leak\nimport server.secret\npub fn bad() -> i64 { return 0 }"
        rej_posix = "package ui.posix\nimport std.fs\npub fn bad2() -> i64 { return 0 }"
        rej_dyn = "package ui.dynbad\npub fn bad3(w: dyn Widget) -> i64 { return 0 }"

        report = c6.generate_web_compile_explain_report(
            build_id="b20261206-c6",
            route_id="route.checkout",
            module_inputs=[
                {
                    "module_id": "mod.header",
                    "logical_path": "ui/header.kova",
                    "source": clean_first_screen,
                    "reachability": "client_first_screen",
                    "island_id": "isl.header",
                    "handler_id": "hdl.menu.toggle",
                },
                {
                    "module_id": "mod.wasm_chart",
                    "logical_path": "ui/chart.kova",
                    "source": "package ui.chart\npub fn calc(n: i64) -> i64 { return n * 2 }",
                    "reachability": "client_first_screen",
                    "ir_uses_simd128_or_heavy_linear_mem": True,
                    "explicit_eager_wasm_budget_approved": False,
                },
                {
                    "module_id": "mod.leak",
                    "logical_path": "ui/leak.kova",
                    "source": rej_server_secret,
                    "reachability": "client_first_screen",
                },
                {
                    "module_id": "mod.posix",
                    "logical_path": "ui/posix.kova",
                    "source": rej_posix,
                    "reachability": "client_lazy_island",
                },
                {
                    "module_id": "mod.dyn",
                    "logical_path": "ui/dyn.kova",
                    "source": rej_dyn,
                    "reachability": "client_lazy_island",
                },
            ],
        )

        self.assertEqual(report["schema_version"], "kova-web-explain.v1")
        by_id = {m["module_id"]: m for m in report["modules"]}
        # Decoy comments/strings did NOT cause false rejection!
        self.assertEqual(by_id["mod.header"]["rejections"], [])
        self.assertEqual(by_id["mod.header"]["partition_target"], "js-esm")
        self.assertGreater(by_id["mod.header"]["required_gzip_bytes"], 50)

        # 4 distinct IR/contract rejection codes explained cleanly:
        all_codes = {r["code"] for m in report["modules"] for r in m["rejections"]}
        self.assertTrue(
            {"KC6_FIRST_SCREEN_WASM_BLOCKED", "KC3_0004", "KC3_0005", "KC2_0001"}.issubset(all_codes),
            msg=f"Got codes: {all_codes}",
        )


if __name__ == "__main__":
    unittest.main()
