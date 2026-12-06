import base64
import json
import os
import pathlib
import re
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.parse
import urllib.request

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tools" / "kova_web"))
import kova_esm_compiler as c2  # noqa: E402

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
    let bump_left = fn(x: i64) -> i64 {
        seq = seq * 10 + x
        return seq
    }
    let res: i64 = bump_left(2) + bump_left(3)
    return res
}
"""


def _cdp_eval_html(page_ws: str, html_doc: str, expr: str) -> dict:
    parsed = urllib.parse.urlparse(page_ws)
    sock = socket.create_connection((parsed.hostname or "127.0.0.1", parsed.port or 80), timeout=10)
    try:
        key = base64.b64encode(os.urandom(16)).decode("ascii")
        req = (
            f"GET {parsed.path} HTTP/1.1\r\nHost: {parsed.netloc}\r\n"
            "Upgrade: websocket\r\nConnection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n"
        )
        sock.sendall(req.encode("ascii"))
        buf = b""
        while b"\r\n\r\n" not in buf:
            buf += sock.recv(4096)
        rx = bytearray(buf.split(b"\r\n\r\n", 1)[1])

        def recv_exact(n: int) -> bytes:
            while len(rx) < n:
                rx.extend(sock.recv(65536))
            out = bytes(rx[:n])
            del rx[:n]
            return out

        def send_cmd(cid: int, method: str, params: dict) -> None:
            raw = json.dumps({"id": cid, "method": method, "params": params}).encode("utf-8")
            mask = os.urandom(4)
            hdr = bytearray([0x81])
            if len(raw) < 126:
                hdr.append(0x80 | len(raw))
            elif len(raw) < 65536:
                hdr.append(0x80 | 126)
                hdr.extend(struct.pack("!H", len(raw)))
            else:
                hdr.append(0x80 | 127)
                hdr.extend(struct.pack("!Q", len(raw)))
            hdr.extend(mask)
            sock.sendall(bytes(hdr) + bytes(b ^ mask[i & 3] for i, b in enumerate(raw)))

        def wait_reply(cid: int) -> dict:
            while True:
                b0, b1 = recv_exact(2)
                ln = b1 & 0x7F
                if ln == 126:
                    ln = struct.unpack("!H", recv_exact(2))[0]
                elif ln == 127:
                    ln = struct.unpack("!Q", recv_exact(8))[0]
                payload = recv_exact(ln)
                if (b0 & 0x0F) == 0x1:
                    msg = json.loads(payload.decode("utf-8"))
                    if msg.get("id") == cid:
                        if "error" in msg:
                            raise RuntimeError(str(msg["error"]))
                        return msg["result"]

        send_cmd(1, "Page.enable", {})
        wait_reply(1)
        send_cmd(2, "Page.getFrameTree", {})
        ft = wait_reply(2)
        fid = ft["frameTree"]["frame"]["id"]
        send_cmd(3, "Page.setDocumentContent", {"frameId": fid, "html": html_doc})
        wait_reply(3)
        send_cmd(4, "Runtime.evaluate", {"expression": expr, "awaitPromise": True, "returnByValue": True})
        return wait_reply(4)["result"]["value"]
    finally:
        sock.close()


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
        self.assertIsNone(re.search(r"(/tmp/|/Users/|/home/)", out_a["esm_source"]))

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
            shutil.copyfile(ROOT / "std/web/esm_runtime.mjs", tdir / "esm_runtime.mjs")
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
            chrome = shutil.which("chromium")
            self.assertIsNotNone(chrome)
            rt_b64 = base64.b64encode((tdir / "esm_runtime.mjs").read_bytes()).decode("ascii")
            hook_b64 = base64.b64encode((tdir / "cleanup_hook.mjs").read_bytes()).decode("ascii")
            browser_mod = (
                compiled["esm_source"]
                .replace('"./esm_runtime.mjs"', f'"data:text/javascript;base64,{rt_b64}"')
                .replace('"./cleanup_hook.mjs"', f'"data:text/javascript;base64,{hook_b64}"')
            )
            mod_b64 = base64.b64encode(browser_mod.encode("utf-8")).decode("ascii")
            html_doc = "<!doctype html><html><body><div id='out'></div></body></html>"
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
            env = {**os.environ, "HOME": tmp, "XDG_CONFIG_HOME": tmp, "XDG_CACHE_HOME": tmp}
            browser = subprocess.Popen(
                [
                    chrome,
                    "--headless=new",
                    "--no-sandbox",
                    "--disable-gpu",
                    "--disable-dev-shm-usage",
                    "--remote-debugging-port=0",
                    f"--user-data-dir={tmp}/chrome-prof",
                    "--no-first-run",
                    "--disable-background-networking",
                    "--disable-extensions",
                    "about:blank",
                ],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                text=True,
                env=env,
                start_new_session=True,
            )
            try:
                cdp_port = None
                deadline = time.monotonic() + 10.0
                while time.monotonic() < deadline:
                    line = browser.stderr.readline() if browser.stderr else ""
                    m = re.search(r"DevTools listening on ws://127\.0\.0\.1:(\d+)/", line)
                    if m:
                        cdp_port = int(m.group(1))
                        break
                self.assertIsNotNone(cdp_port)
                opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
                page_ws = None
                for _ in range(50):
                    with opener.open(f"http://127.0.0.1:{cdp_port}/json/list", timeout=5) as r:
                        targets = json.loads(r.read().decode("utf-8"))
                    page_ws = next((t["webSocketDebuggerUrl"] for t in targets if t.get("type") == "page"), None)
                    if page_ws:
                        break
                    time.sleep(0.05)
                self.assertIsNotNone(page_ws)
                b_val = _cdp_eval_html(page_ws, html_doc, eval_js)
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
            finally:
                if browser.stderr:
                    browser.stderr.close()
                try:
                    os.killpg(browser.pid, 15)
                except ProcessLookupError:
                    pass
                try:
                    browser.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    browser.kill()
                    browser.wait()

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


if __name__ == "__main__":
    unittest.main()
