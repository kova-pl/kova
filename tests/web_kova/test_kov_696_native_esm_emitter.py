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
import kova_esm_compiler as c2  # noqa: E402
from chromium_devtools import chromium_devtools, evaluate_chromium, find_chromium  # noqa: E402

PORTABLE_KOVA_MODULE = """
package web.demo

pub struct CounterState {
    pub value: i64,
    pub label: String,
}

pub enum StepAction {
    Add(i64),
    Reset,
}

pub fn step_counter(state: CounterState, action: StepAction) -> CounterState {
    let mut next: CounterState = state
    match action {
        .Add(delta) => {
            next.value = next.value + delta
        },
        .Reset => {
            next.value = 0
        },
    }
    return next
}

pub fn checked_sum_range(limit: i64) -> i64 {
    let mut i: i64 = 1
    let mut acc: i64 = 0
    while i <= limit {
        acc += i
        i += 1
    }
    return acc
}

pub fn i64_exact_boundary(a: i64, b: i64) -> i64 {
    return a + b
}

pub fn f64_recip(x: f64) -> f64 {
    return 1.0 / x
}

pub fn utf8_extract(title: String, start_b: i64, end_b: i64) -> String {
    return title.utf8_slice(start_b, end_b)
}

pub fn settle_with_cleanup(amount: i64, fail_now: bool) -> Result[i64, String] {
    defer log_cleanup("defer_normal_or_err")
    errdefer log_cleanup("errdefer_only_err")
    if fail_now {
        return Err("aborted")
    }
    return Ok(amount * 2)
}

pub fn eval_order_probe() -> i64 {
    let mut seq: i64 = 1
    let bump_left = |x: i64| -> i64 {
        seq = seq * 10 + x
        return seq
    }
    let res: i64 = bump_left(2) + bump_left(3)
    return res
}
"""


class TestKov696NativeEsmEmitter(unittest.TestCase):
    def test_reproducibility_no_host_paths_and_measured_size_report(self) -> None:
        out_a = c2.compile_kova_to_esm(
            "web/demo.kova",
            PORTABLE_KOVA_MODULE,
            external_imports={"web.demo.log_cleanup": "./cleanup_hook.mjs"},
        )
        out_b = c2.compile_kova_to_esm(
            "web/demo.kova",
            PORTABLE_KOVA_MODULE,
            external_imports={"web.demo.log_cleanup": "./cleanup_hook.mjs"},
        )
        self.assertEqual(out_a["sha256_hex"], out_b["sha256_hex"])
        self.assertEqual(out_a["esm_source"], out_b["esm_source"])
        self.assertIsNone(re.search(r"(/tmp/|/[U]sers/|/home/)", out_a["esm_source"]))

        sizes = out_a["size_report"]
        self.assertGreater(sizes["runtime_mjs"]["raw_bytes"], 500)
        self.assertGreater(sizes["runtime_mjs"]["gzip_bytes"], 200)
        self.assertGreater(sizes["emitted_module_mjs"]["raw_bytes"], 300)
        print("C2 measured sizes:", json.dumps(sizes))

    def test_node_wasm_and_real_chromium_execution_plus_unknown_diagnostics(self) -> None:
        compiled = c2.compile_kova_to_esm(
            "web/demo.kova",
            PORTABLE_KOVA_MODULE,
            runtime_import_specifier="./esm_runtime.mjs",
            external_imports={"web.demo.log_cleanup": "./cleanup_hook.mjs"},
        )

        with tempfile.TemporaryDirectory(prefix="kova-c2-exec-", ignore_cleanup_errors=True) as tmp:
            tdir = pathlib.Path(tmp)
            shutil.copyfile(ROOT / "runtime/web/esm_runtime.mjs", tdir / "esm_runtime.mjs")
            (tdir / "demo.mjs").write_text(compiled["esm_source"], encoding="utf-8")
            (tdir / "cleanup_hook.mjs").write_text(
                "export const cleanupEvents = [];\nexport function log_cleanup(tag){ cleanupEvents.push(tag); }\n",
                encoding="utf-8",
            )

            # 1) Execute in Node.js AND cross-check against real WebAssembly i64/sum kernel!
            node_driver = """
import * as demo from "./demo.mjs";
import { cleanupEvents } from "./cleanup_hook.mjs";

// Minimal Wasm module exporting sum1toN(i32)->i32 and add64(i64,i64)->i64
const sec = (id, b) => [id, b.length, ...b];
const fnB = (ops) => [ops.length, ...ops];
const wasmBytes = new Uint8Array([
  0x00,0x61,0x73,0x6d, 0x01,0x00,0x00,0x00,
  ...sec(1, [2, 0x60, 1, 0x7f, 1, 0x7f, 0x60, 2, 0x7e, 0x7e, 1, 0x7e]),
  ...sec(3, [2, 0, 1]),
  ...sec(7, [2, 4, ...Buffer.from("sumN"), 0, 0, 5, ...Buffer.from("add64"), 0, 1]),
  ...sec(10, [
    2,
    ...fnB([0, 0x20,0, 0x20,0, 0x41,1, 0x6a, 0x6c, 0x41,2, 0x6e, 0x0b]),
    ...fnB([0, 0x20,0, 0x20,1, 0x7c, 0x0b])
  ])
]);
const wasm = new WebAssembly.Instance(new WebAssembly.Module(wasmBytes), {}).exports;

// Verify MVS struct copy isolation + enum match
const orig = { value: 10n, label: "initial" };
const next = demo.step_counter(orig, { $tag: "Add", val: 5n });
if (orig.value !== 10n || next.value !== 15n) throw new Error("MVS isolation broken");

// Verify loop vs Wasm
const esmSum = demo.checked_sum_range(100n);
const wasmSum = BigInt(wasm.sumN(100));
if (esmSum !== wasmSum || esmSum !== 5050n) throw new Error("Loop sum mismatch");

// Verify 64-bit exact boundary vs Wasm
const a = 9007199254740993n, b = 2n;
if (demo.i64_exact_boundary(a, b) !== wasm.add64(a, b)) throw new Error("i64 boundary mismatch");

// Verify -0.0 preservation
if (!Object.is(demo.f64_recip(-0.0), -Infinity)) throw new Error("-0.0 sign lost");

// Verify UTF-8 Emoji/CJK slice & mid-codepoint trap
const sliced = demo.utf8_extract("🚀Kova中文", 4n, 8n);
let utf8Trapped = null;
try { demo.utf8_extract("🚀Kova中文", 1n, 4n); } catch (e) { utf8Trapped = e.trapCode; }

// Verify overflow trap
let overflowTrapped = null;
try { demo.i64_exact_boundary((1n << 63n) - 1n, 1n); } catch (e) { overflowTrapped = e.trapCode; }

// Verify Result + defer / errdefer LIFO unwinding
cleanupEvents.length = 0;
const okRes = demo.settle_with_cleanup(21n, false);
const okCleanups = [...cleanupEvents];
cleanupEvents.length = 0;
const errRes = demo.settle_with_cleanup(21n, true);
const errCleanups = [...cleanupEvents];

// Verify left-to-right evaluation order (seq=1 -> bump(2)=>12 -> bump(3)=>123 -> 12+123=135)
const orderVal = demo.eval_order_probe().toString();

process.stdout.write(JSON.stringify({
  sliced, utf8Trapped, overflowTrapped,
  okVal: okRes.val.toString(), okCleanups,
  errVal: errRes.err, errCleanups,
  orderVal
}));
"""
            (tdir / "run_check.mjs").write_text(node_driver, encoding="utf-8")
            proc = subprocess.run(["node", str(tdir / "run_check.mjs")], check=True, capture_output=True, text=True)
            res = json.loads(proc.stdout)
            self.assertEqual(res["sliced"], "Kova")
            self.assertEqual(res["utf8Trapped"], "invalid_utf8_char_boundary")
            self.assertEqual(res["overflowTrapped"], "integer_overflow")
            self.assertEqual(res["okVal"], "42")
            self.assertEqual(res["okCleanups"], ["defer_normal_or_err"])
            self.assertEqual(res["errVal"], "aborted")
            self.assertEqual(res["errCleanups"], ["errdefer_only_err", "defer_normal_or_err"])
            self.assertEqual(res["orderVal"], "135")

            # 2) Execute the EXACT compiler-emitted ESM inside real Headless Chromium via inline Blob/Data module URL!
            chrome = find_chromium()
            self.assertIsNotNone(chrome, "Install Chromium or set KOVA_CHROMIUM")
            rt_b64 = base64.b64encode((tdir / "esm_runtime.mjs").read_bytes()).decode("ascii")
            hook_b64 = base64.b64encode((tdir / "cleanup_hook.mjs").read_bytes()).decode("ascii")
            browser_mod = (
                compiled["esm_source"]
                .replace('"./esm_runtime.mjs"', f'"data:text/javascript;base64,{rt_b64}"')
                .replace('"./cleanup_hook.mjs"', f'"data:text/javascript;base64,{hook_b64}"')
            )
            mod_b64 = base64.b64encode(browser_mod.encode("utf-8")).decode("ascii")
            eval_js = f"""
            import("data:text/javascript;base64,{mod_b64}").then((m) => {{
              const s0 = {{ value: 7n, label: "browser" }};
              const s1 = m.step_counter(s0, {{ $tag: "Add", val: 35n }});
              return {{
                orig: s0.value.toString(),
                updated: s1.value.toString(),
                sum50: m.checked_sum_range(50n).toString(),
                i64Exact: m.i64_exact_boundary(9007199254740993n, 2n).toString(),
                utf8: m.utf8_extract("🚀Kova浏览器", 4n, 8n)
              }};
            }})
            """
            with chromium_devtools(chrome) as (page_ws, _):
                b_val = evaluate_chromium(page_ws, eval_js)
                self.assertEqual(
                    b_val,
                    {
                        "orig": "7",
                        "updated": "42",
                        "sum50": "1275",
                        "i64Exact": "9007199254740995",
                        "utf8": "Kova",
                    },
                )

        # 3) Verify Unknown / unsupported constructs fail closed with stable KC2_0001 diagnostic
        bad_dyn_kova = """
        package web.bad
        pub fn run_unknown(x: dyn Widget) -> i64 {
            return 0
        }
        """
        with self.assertRaises(c2.EsmCompileError) as ctx:
            c2.compile_kova_to_esm("web/bad.kova", bad_dyn_kova)
        self.assertEqual(ctx.exception.code, "KC2_0001")


    def test_compound_assignments_nested_fields_index_lvalues_and_eval_order(self) -> None:
        compound_kova = """
        package web.compound

        pub struct Inner {
            pub count: i64,
            pub ratio: f64,
        }

        pub struct Outer {
            pub inner: Inner,
            pub weight: f64,
        }

        pub fn f64_compound_ops(start: f64) -> f64 {
            let mut x: f64 = start
            x += 2.5
            x -= 0.5
            x *= 2.0
            x /= 4.0
            x %= 2.0
            return x
        }

        pub fn i64_compound_ops(start: i64) -> i64 {
            let mut x: i64 = start
            x += 10
            x -= 2
            x *= 3
            x /= 4
            x %= 5
            return x
        }

        pub fn i64_mul_overflow(a: i64, b: i64) -> i64 {
            let mut x: i64 = a
            x *= b
            return x
        }

        pub fn i64_div_zero(a: i64, b: i64) -> i64 {
            let mut x: i64 = a
            x /= b
            return x
        }

        pub fn nested_field_compound(o: Outer) -> Outer {
            let mut cur: Outer = o
            cur.weight += 1.25
            cur.inner.count += 7
            cur.inner.count *= 2
            cur.inner.ratio += 0.5
            cur.inner.ratio *= 3.0
            return cur
        }

        pub fn index_lvalue_ops() -> Vec[i64] {
            let mut v: Vec[i64] = vec_new(10, 20, 30)
            v[0] = 5
            v[1] += 7
            v[2] *= 2
            return v
        }

        pub fn index_f64_and_nested_struct() -> f64 {
            let mut vf: Vec[f64] = vec_new(1.5, 2.5)
            vf[0] += 3.5
            let mut items: Vec[Inner] = vec_new(Inner { count: 4, ratio: 1.25 })
            items[0].count += 6
            items[0].ratio += 0.75
            return vf[0] + items[0].ratio
        }

        pub fn index_oob_write(idx: i64) -> i64 {
            let mut v: Vec[i64] = vec_new(1, 2)
            v[idx] = 9
            return v[0]
        }

        pub fn lvalue_eval_order_once() -> i64 {
            let mut trace: i64 = 0
            let mut grid: Vec[Vec[i64]] = vec_new(vec_new(10, 20), vec_new(100, 200))
            let pick_row = || -> i64 {
                trace = trace * 10 + 1
                return 1
            }
            let pick_col = || -> i64 {
                trace = trace * 10 + 2
                return 1
            }
            let pick_rhs = || -> i64 {
                trace = trace * 10 + 3
                return 45
            }
            grid[pick_row()][pick_col()] += pick_rhs()
            return trace * 1000 + grid[1][1]
        }

        pub fn var_compound_lhs_snapshot() -> i64 {
            let mut x: i64 = 10
            let bump = || -> i64 {
                x = 100
                return 5
            }
            x += bump()
            return x
        }
        """
        compiled = c2.compile_kova_to_esm(
            "web/compound.kova",
            compound_kova,
            runtime_import_specifier="./esm_runtime.mjs",
        )
        self.assertIn("function __kvVecSet(", compiled["esm_source"])
        self.assertIn("function __kvVecAt(", compiled["esm_source"])

        with tempfile.TemporaryDirectory(prefix="kova-c2-compound-", ignore_cleanup_errors=True) as tmp:
            tdir = pathlib.Path(tmp)
            shutil.copyfile(ROOT / "runtime/web/esm_runtime.mjs", tdir / "esm_runtime.mjs")
            (tdir / "compound.mjs").write_text(compiled["esm_source"], encoding="utf-8")

            driver = """
import * as m from "./compound.mjs";

const fRes = m.f64_compound_ops(3.0);
const iRes = m.i64_compound_ops(4n).toString();

let mulOverflowTrap = null;
try { m.i64_mul_overflow((1n << 62n), 4n); } catch (e) { mulOverflowTrap = e.trapCode; }

let divZeroTrap = null;
try { m.i64_div_zero(10n, 0n); } catch (e) { divZeroTrap = e.trapCode; }

const origOuter = { inner: { count: 3n, ratio: 1.0 }, weight: 2.0 };
const nextOuter = m.nested_field_compound(origOuter);

const vecRes = m.index_lvalue_ops().map((x) => x.toString());
const nestedIdxRes = m.index_f64_and_nested_struct();

let oobTrap = null;
try { m.index_oob_write(5n); } catch (e) { oobTrap = e.trapCode; }

const evalOrder = m.lvalue_eval_order_once().toString();
const varSnap = m.var_compound_lhs_snapshot().toString();

process.stdout.write(JSON.stringify({
  fRes,
  iRes,
  mulOverflowTrap,
  divZeroTrap,
  origCount: origOuter.inner.count.toString(),
  origWeight: origOuter.weight,
  nextCount: nextOuter.inner.count.toString(),
  nextRatio: nextOuter.inner.ratio,
  nextWeight: nextOuter.weight,
  vecRes,
  nestedIdxRes,
  oobTrap,
  evalOrder,
  varSnap
}));
"""
            (tdir / "run_compound.mjs").write_text(driver, encoding="utf-8")
            proc = subprocess.run(["node", str(tdir / "run_compound.mjs")], check=True, capture_output=True, text=True)
            res = json.loads(proc.stdout)

            # f64: (((3.0 + 2.5) - 0.5) * 2.0) / 4.0 % 2.0 = (5.0 * 2.0) / 4.0 % 2.0 = 2.5 % 2.0 = 0.5
            self.assertAlmostEqual(res["fRes"], 0.5)
            # i64: (((4 + 10) - 2) * 3) / 4 % 5 = (12 * 3) / 4 % 5 = 9 % 5 = 4
            self.assertEqual(res["iRes"], "4")
            self.assertEqual(res["mulOverflowTrap"], "integer_overflow")
            self.assertEqual(res["divZeroTrap"], "divide_by_zero")
            # MVS isolation + nested field compound updates
            self.assertEqual(res["origCount"], "3")
            self.assertAlmostEqual(res["origWeight"], 2.0)
            self.assertEqual(res["nextCount"], "20")
            self.assertAlmostEqual(res["nextRatio"], 4.5)
            self.assertAlmostEqual(res["nextWeight"], 3.25)
            # Vector index writes & nested struct-in-vec
            self.assertEqual(res["vecRes"], ["5", "27", "60"])
            self.assertAlmostEqual(res["nestedIdxRes"], 7.0)
            self.assertEqual(res["oobTrap"], "index_out_of_bounds")
            # Strict row(1) -> col(2) -> rhs(3) once each, and grid[1][1] = 200 + 45 = 245
            self.assertEqual(res["evalOrder"], "123245")
            # LHS var snapshot (10) taken before RHS closure mutates x=100 -> 10 + 5 = 15
            self.assertEqual(res["varSnap"], "15")

        # Fail-closed diagnostics for unsupported compound assignment and invalid lvalues
        bad_str_compound = """
        package web.bad
        pub fn bad_str() -> String {
            let mut s: String = "a"
            s += "b"
            return s
        }
        """
        with self.assertRaises(c2.EsmCompileError) as ctx_str:
            c2.compile_kova_to_esm("web/bad_str.kova", bad_str_compound)
        self.assertEqual(ctx_str.exception.code, "KC2_0002")

        bad_str_idx = """
        package web.bad
        pub fn bad_idx() -> String {
            let mut s: String = "abc"
            s[0] = "z"
            return s
        }
        """
        with self.assertRaises(c2.EsmCompileError) as ctx_idx:
            c2.compile_kova_to_esm("web/bad_idx.kova", bad_str_idx)
        self.assertEqual(ctx_idx.exception.code, "KC2_0002")

        bad_call_target = """
        package web.bad
        fn get_n() -> i64 { return 1 }
        pub fn bad_target() -> i64 {
            get_n() = 2
            return 0
        }
        """
        with self.assertRaises(c2.EsmCompileError) as ctx_tgt:
            c2.compile_kova_to_esm("web/bad_tgt.kova", bad_call_target)
        self.assertEqual(ctx_tgt.exception.code, "KC2_0002")

        # Real Kova source: unsupported compound operators emit stable KC2_0002 (no bare SyntaxError)
        for bad_op in ("^=", "&=", "|=", "<<=", ">>="):
            bad_op_src = f"""
            package web.bad
            pub fn bad_op_fn() -> i64 {{
                let mut x: i64 = 1
                x {bad_op} 2
                return x
            }}
            """
            with self.assertRaises(c2.EsmCompileError) as ctx_op:
                c2.compile_kova_to_esm("web/bad_op.kova", bad_op_src)
            self.assertEqual(ctx_op.exception.code, "KC2_0002", f"Expected KC2_0002 for {bad_op}")

        # Immutable bindings, non-mut params, rvalue temporaries, and non-Vec containers must fail closed
        invalid_lvalue_cases = [
            (
                "immutable_let",
                """
                package web.bad
                pub fn f() -> i64 {
                    let x: i64 = 1
                    x += 2
                    return x
                }
                """,
            ),
            (
                "non_mut_param",
                """
                package web.bad
                pub fn f(x: i64) -> i64 {
                    x += 1
                    return x
                }
                """,
            ),
            (
                "immutable_struct_field",
                """
                package web.bad
                pub struct S { pub v: i64 }
                pub fn f(s: S) -> S {
                    s.v += 1
                    return s
                }
                """,
            ),
            (
                "immutable_vec_index",
                """
                package web.bad
                pub fn f() -> Vec[i64] {
                    let v: Vec[i64] = vec_new(1, 2)
                    v[0] += 1
                    return v
                }
                """,
            ),
            (
                "shadowed_immutable",
                """
                package web.bad
                pub fn f() -> i64 {
                    let mut x: i64 = 1
                    let x: i64 = 2
                    x += 1
                    return x
                }
                """,
            ),
            (
                "rvalue_method_get_field",
                """
                package web.bad
                pub struct Item { pub count: i64 }
                pub fn f() -> i64 {
                    let mut items: Vec[Item] = vec_new(Item { count: 1 })
                    items.get(0).count += 10
                    return items[0].count
                }
                """,
            ),
            (
                "rvalue_call_field",
                """
                package web.bad
                pub struct Item { pub count: i64 }
                fn make_item() -> Item { return Item { count: 1 } }
                pub fn f() -> i64 {
                    make_item().count += 99
                    return 0
                }
                """,
            ),
            (
                "non_vec_struct_index",
                """
                package web.bad
                pub struct S { pub v: i64 }
                pub fn f() -> i64 {
                    let mut s: S = S { v: 1 }
                    s[0] += 1
                    return s.v
                }
                """,
            ),
            (
                "readonly_slice_index",
                """
                package web.bad
                pub fn f(mut xs: []i64) -> i64 {
                    xs[0] += 1
                    return 0
                }
                """,
            ),
        ]
        for label, bad_src in invalid_lvalue_cases:
            with self.assertRaises(c2.EsmCompileError, msg=f"Case {label} must fail") as ctx_bad:
                c2.compile_kova_to_esm(f"web/{label}.kova", bad_src)
            self.assertEqual(ctx_bad.exception.code, "KC2_0002", f"Case {label} expected KC2_0002")

    def test_oob_index_skips_rhs_and_match_variant_payload_typing(self) -> None:
        # 1) OOB index on compound assignment must trap before evaluating RHS side effects
        oob_src = """
        package web.oob
        pub fn trigger_oob() -> i64 {
            let mut v: Vec[i64] = vec_new(10, 20)
            v[5] += record_rhs()
            return v[0]
        }
        """
        compiled_oob = c2.compile_kova_to_esm(
            "web/oob.kova",
            oob_src,
            runtime_import_specifier="./esm_runtime.mjs",
            external_imports={"web.oob.record_rhs": "./rhs_hook.mjs"},
        )

        # 2) Same-named variants across two enums + Result[f64, String] with shadowed outer i64 var
        match_src = """
        package web.matchty

        pub enum E1 { Val(i64) }
        pub enum E2 { Val(f64) }

        pub fn add_e1(x: E1, delta: i64) -> i64 {
            match x {
                .Val(v) => {
                    let mut y = v
                    y += delta
                    return y
                },
            }
            return 0
        }

        pub fn add_e2(x: E2, delta: f64) -> f64 {
            match x {
                .Val(v) => {
                    let mut y = v
                    y += delta
                    return y
                },
            }
            return 0.0
        }

        pub fn match_result_shadowed(res: Result[f64, String]) -> f64 {
            let v: i64 = 0
            match res {
                .Ok(v) => {
                    let mut acc = v
                    acc += 2.5
                    return acc
                },
                .Err(msg) => {
                    if msg == "bad" {
                        return -1.0
                    }
                    return -2.0
                },
            }
            return 0.0
        }
        """
        compiled_match = c2.compile_kova_to_esm(
            "web/matchty.kova",
            match_src,
            runtime_import_specifier="./esm_runtime.mjs",
        )

        with tempfile.TemporaryDirectory(prefix="kova-c2-match-", ignore_cleanup_errors=True) as tmp:
            tdir = pathlib.Path(tmp)
            shutil.copyfile(ROOT / "runtime/web/esm_runtime.mjs", tdir / "esm_runtime.mjs")
            (tdir / "rhs_hook.mjs").write_text(
                "export let rhsCalls = 0;\nexport function record_rhs(){ rhsCalls += 1; return 7n; }\n",
                encoding="utf-8",
            )
            (tdir / "oob.mjs").write_text(compiled_oob["esm_source"], encoding="utf-8")
            (tdir / "matchty.mjs").write_text(compiled_match["esm_source"], encoding="utf-8")

            driver = """
import * as oob from "./oob.mjs";
import { rhsCalls } from "./rhs_hook.mjs";
import * as mt from "./matchty.mjs";
import * as kv from "./esm_runtime.mjs";

let oobTrap = null;
try { oob.trigger_oob(); } catch (e) { oobTrap = e.trapCode; }

const e1Ok = mt.add_e1({ $tag: "Val", val: 40n }, 2n).toString();
let e1Overflow = null;
try { mt.add_e1({ $tag: "Val", val: (1n << 63n) - 1n }, 1n); } catch (e) { e1Overflow = e.trapCode; }

const e2Ok = mt.add_e2({ $tag: "Val", val: 1.5 }, 0.75);
const resOk = mt.match_result_shadowed(kv.Ok(1.5));
const resErr = mt.match_result_shadowed(kv.Err("bad"));

process.stdout.write(JSON.stringify({
  oobTrap, rhsCalls, e1Ok, e1Overflow, e2Ok, resOk, resErr
}));
"""
            (tdir / "run.mjs").write_text(driver, encoding="utf-8")
            proc = subprocess.run(["node", str(tdir / "run.mjs")], check=True, capture_output=True, text=True)
            out = json.loads(proc.stdout)
            self.assertEqual(out["oobTrap"], "index_out_of_bounds")
            self.assertEqual(out["rhsCalls"], 0)
            self.assertEqual(out["e1Ok"], "42")
            self.assertEqual(out["e1Overflow"], "integer_overflow")
            self.assertAlmostEqual(out["e2Ok"], 2.25)
            self.assertAlmostEqual(out["resOk"], 4.0)
            self.assertAlmostEqual(out["resErr"], -1.0)

    def test_hir_uam_projection_reinit_and_closure_body_facts(self) -> None:
        # 1) Writing field or index of moved root must report KFCT0002 (and fail C2 gate KC2_0001)
        uam_field = """
        package web.uam
        pub struct Boxed { pub count: i64 }
        pub fn f() -> i64 {
            let mut b: Boxed = Boxed { count: 1 }
            let taken = move b
            b.count = 99
            return taken.count
        }
        """
        with self.assertRaises(c2.EsmCompileError) as ctx_f:
            c2.compile_kova_to_esm("web/uam_f.kova", uam_field)
        self.assertEqual(ctx_f.exception.code, "KC2_0001")
        self.assertIn("KFCT0002", str(ctx_f.exception))

        uam_idx = """
        package web.uam
        pub fn f() -> i64 {
            let mut v: Vec[i64] = vec_new(1, 2)
            let taken = move v
            v[0] = 99
            return taken[0]
        }
        """
        with self.assertRaises(c2.EsmCompileError) as ctx_i:
            c2.compile_kova_to_esm("web/uam_i.kova", uam_idx)
        self.assertEqual(ctx_i.exception.code, "KC2_0001")
        self.assertIn("KFCT0002", str(ctx_i.exception))

        # 2) Re-initializing partially moved field or whole struct clears moved_subplaces
        reinit_ok = """
        package web.uam
        pub struct Pair { pub token: String, pub id: i64 }
        pub fn reinit_field_and_whole() -> i64 {
            let mut p: Pair = Pair { token: "a", id: 1 }
            let _t1 = move p.token
            p.token = "fresh"
            let _copy1 = p
            let _t2 = move p.token
            p = Pair { token: "whole", id: 2 }
            return p.id
        }
        """
        compiled_ok = c2.compile_kova_to_esm("web/reinit.kova", reinit_ok)
        self.assertIn("reinit_field_and_whole", compiled_ok["exported_functions"])

        # 3) Closure body scanning captures assign/let/control-flow and negative lookups
        closure_src = """
        package web.uam
        pub fn closure_facts(flag: bool) -> i64 {
            let mut trace: i64 = 0
            let cb = || -> i64 {
                if flag {
                    trace += 1
                    let _r = missing_helper()
                }
                return trace
            }
            return cb()
        }
        """
        engine = c2.hir_facts.FactQueryEngine(ir_schema_version=1)
        res = engine.analyze_sources({"web/closure.kova": closure_src}, mode="clean")
        fn_sum = res["functions"][0]
        self.assertIn("trace", fn_sum["closure_captures"])
        self.assertIn("flag", fn_sum["closure_captures"])
        self.assertIn("web.uam.missing_helper", fn_sum["negative_lookup_symbols"])

if __name__ == "__main__":
    unittest.main()
