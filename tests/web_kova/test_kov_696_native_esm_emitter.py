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
            let mut v: Vec[i64] = vec_new(100, 200)
            let pick_vec = || -> Vec[i64] {
                trace = trace * 10 + 1
                return v
            }
            let pick_idx = || -> i64 {
                trace = trace * 10 + 2
                return 1
            }
            let pick_rhs = || -> i64 {
                trace = trace * 10 + 3
                return 45
            }
            pick_vec()[pick_idx()] += pick_rhs()
            return trace * 1000 + v[1]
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
  evalOrder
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
            # Strict receiver(1) -> index(2) -> rhs(3) once each, and v[1] = 200 + 45 = 245
            self.assertEqual(res["evalOrder"], "123245")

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

        # Direct AST check: unsupported compound operator never silently degrades to overwrite
        fake_fn = {
            "name": "bad_op_fn",
            "body": [
                {
                    "stmt": "assign",
                    "op": "^=",
                    "target": {"expr": "var", "name": "x"},
                    "value": {"expr": "int", "value": 1},
                }
            ],
        }
        cg = c2._FnCodegen(fake_fn, set(), {"x": "i64"})
        with self.assertRaises(c2.EsmCompileError) as ctx_op:
            cg.emit_block(fake_fn["body"], "  ")
        self.assertEqual(ctx_op.exception.code, "KC2_0002")

if __name__ == "__main__":
    unittest.main()
