import json
import pathlib
import subprocess
import sys
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tools" / "kova_web"))
import kova_esm_compiler as c3  # noqa: E402


class TestKov697HostPromiseCancel(unittest.TestCase):
    def test_compile_time_no_suspend_no_alloc_env_and_posix_gates(self) -> None:
        bad_no_suspend = """
        package web.c3
        fn helper_io() -> i64 {
            let _x = sleep_ms(10)
            return 1
        }
        @no_suspend
        pub fn ui_tick() -> i64 {
            return helper_io()
        }
        """
        with self.assertRaises(c3.EsmCompileError) as ctx1:
            c3.verify_c3_host_and_async_contracts(bad_no_suspend, "browser_main")
        self.assertEqual(ctx1.exception.code, "KC3_0001")

        bad_no_alloc = """
        package web.c3
        pub struct Boxed { pub v: i64 }
        @no_alloc
        pub fn hot_loop(x: i64) -> Boxed {
            return Boxed { v: x }
        }
        """
        with self.assertRaises(c3.EsmCompileError) as ctx2:
            c3.verify_c3_host_and_async_contracts(bad_no_alloc, "browser_main")
        self.assertEqual(ctx2.exception.code, "KC3_0002")

        with self.assertRaises(c3.EsmCompileError) as ctx3:
            c3.verify_c3_host_and_async_contracts("package web.c3\nimport web.dom\npub fn f() -> i64 { return 0 }", "server_esm")
        self.assertEqual(ctx3.exception.code, "KC3_0004")

        with self.assertRaises(c3.EsmCompileError) as ctx4:
            c3.verify_c3_host_and_async_contracts("package web.c3\nimport server.secret\npub fn f() -> i64 { return 0 }", "browser_main")
        self.assertEqual(ctx4.exception.code, "KC3_0004")

        with self.assertRaises(c3.EsmCompileError) as ctx5:
            c3.verify_c3_host_and_async_contracts("package web.c3\nimport std.fs\npub fn f() -> i64 { return 0 }", "browser_main")
        self.assertEqual(ctx5.exception.code, "KC3_0005")

    def test_six_exit_outcomes_lifo_cleanup_late_write_suppression_and_webcrypto(self) -> None:
        rt_url = json.dumps((ROOT / "runtime/web/host_async_runtime.mjs").as_uri())
        esm_url = json.dumps((ROOT / "runtime/web/esm_runtime.mjs").as_uri())
        js = f"""
import {{ runStructuredAsync, SingleWriterBox, webHostCaps }} from {rt_url};
import {{ Ok, Err, trap }} from {esm_url};

const log = [];

const rOk = await runStructuredAsync({{}}, async (scope) => {{
  scope.defer(() => log.push("ok:d1"));
  scope.defer(() => log.push("ok:d2"));
  scope.errdefer(() => log.push("ok:errdefer_must_not_run"));
  return Ok(42n);
}});
const okLog = log.splice(0);

const rErr = await runStructuredAsync({{}}, async (scope) => {{
  scope.defer(() => log.push("err:d1"));
  scope.errdefer(() => log.push("err:ed2"));
  return Err("bad_input");
}});
const errLog = log.splice(0);

const rTrap = await runStructuredAsync({{}}, async (scope) => {{
  scope.defer(() => log.push("trap:d1"));
  trap("invariant_failed", "boom");
}});
const trapLog = log.splice(0);

const stateBox = new SingleWriterBox({{ count: 10n }});
let latePromiseDone = null;
const rTimeout = await runStructuredAsync({{ timeoutMs: 25 }}, async (scope) => {{
  scope.defer(() => log.push("timeout:cleanup"));
  return await stateBox.withMut(scope, async () => {{
    latePromiseDone = new Promise((resolve) => setTimeout(() => resolve({{ count: 999n }}), 60));
    return await latePromiseDone;
  }});
}});
await latePromiseDone;
const timeoutLog = log.splice(0);

const parentCtrl = new AbortController();
setTimeout(() => parentCtrl.abort("user_navigated_away"), 15);
const rCancel = await runStructuredAsync({{ parentSignal: parentCtrl.signal }}, async (scope) => {{
  scope.defer(() => log.push("cancel:d1"));
  await webHostCaps.sleepMs(scope, 200);
  return Ok(1n);
}});
const cancelLog = log.splice(0);

const fakeFailFetch = async () => {{ throw new TypeError("DNS_PROBE_FINISHED_NXDOMAIN"); }};
const rHostRej = await runStructuredAsync({{}}, async (scope) => {{
  scope.errdefer(() => log.push("hostrej:ed1"));
  return await webHostCaps.fetchText(scope, "https://invalid.kova", fakeFailFetch);
}});
const hostRejLog = log.splice(0);

const sharedBox = new SingleWriterBox({{ v: 1n }});
let swConflict = null;
await runStructuredAsync({{}}, async (s1) => {{
  const p1 = sharedBox.withMut(s1, async (d) => {{
    await webHostCaps.sleepMs(s1, 30);
    return {{ v: d.v + 1n }};
  }});
  const r2 = await runStructuredAsync({{}}, async (s2) => {{
    return await sharedBox.withMut(s2, async (d) => ({{ v: d.v + 2n }}));
  }});
  swConflict = r2;
  await p1;
}});

const sha = await webHostCaps.sha256Hex("kova-c3");
const randLen = webHostCaps.randomBytesBounded(16).length;

process.stdout.write(JSON.stringify({{
  rOk: {{ exitKind: rOk.exitKind, val: rOk.result.val.toString(), okLog }},
  rErr: {{ exitKind: rErr.exitKind, err: rErr.result.err, errLog }},
  rTrap: {{ exitKind: rTrap.exitKind, trapCode: rTrap.trapCode, trapLog }},
  rTimeout: {{
    exitKind: rTimeout.exitKind,
    suppressed: rTimeout.suppressedLateWrites,
    boxStill10: stateBox.readSnapshot().count.toString(),
    timeoutLog
  }},
  rCancel: {{ exitKind: rCancel.exitKind, cancelLog }},
  rHostRej: {{ exitKind: rHostRej.exitKind, hostRejLog }},
  swConflict: {{ exitKind: swConflict.exitKind, trapCode: swConflict.trapCode }},
  sha,
  randLen
}}));
"""
        proc = subprocess.run(["node", "--input-type=module", "-e", js], check=True, capture_output=True, text=True)
        out = json.loads(proc.stdout)
        self.assertEqual(out["rOk"], {"exitKind": "NormalOk", "val": "42", "okLog": ["ok:d2", "ok:d1"]})
        self.assertEqual(out["rErr"], {"exitKind": "ResultErr", "err": "bad_input", "errLog": ["err:ed2", "err:d1"]})
        self.assertEqual(out["rTrap"], {"exitKind": "TrapAbort", "trapCode": "invariant_failed", "trapLog": ["trap:d1"]})
        self.assertEqual(out["rTimeout"]["exitKind"], "TimeoutExpired")
        self.assertEqual(out["rTimeout"]["suppressed"], 1)
        self.assertEqual(out["rTimeout"]["boxStill10"], "10")
        self.assertEqual(out["rTimeout"]["timeoutLog"], ["timeout:cleanup"])
        self.assertEqual(out["rCancel"], {"exitKind": "CancelledAbort", "cancelLog": ["cancel:d1"]})
        self.assertEqual(out["rHostRej"], {"exitKind": "HostRejected", "hostRejLog": ["hostrej:ed1"]})
        self.assertEqual(out["swConflict"], {"exitKind": "TrapAbort", "trapCode": "single_writer_conflict"})
        self.assertEqual(len(out["sha"]), 64)
        self.assertEqual(out["randLen"], 16)


    def test_match_effects_and_transitive_alloc_propagation(self) -> None:
        # 1) Suspend inside match arm violates @no_suspend, @no_alloc, and @temp_ro_across_await
        for ann, expected_code in (
            ("@no_suspend", "KC3_0001"),
            ("@no_alloc", "KC3_0002"),
            ("@temp_ro_across_await", "KC3_0003"),
        ):
            src = f"""
            package web.c3
            pub enum Mode {{ Fast, Slow }}
            {ann}
            pub fn run_arm_suspend(m: Mode) -> i64 {{
                match m {{
                    .Fast => {{ return 1 }},
                    .Slow => {{
                        let _t = sleep_ms(5)
                        return 2
                    }},
                }}
                return 0
            }}
            """
            with self.assertRaises(c3.EsmCompileError) as ctx:
                c3.verify_c3_host_and_async_contracts(src, "browser_main")
            self.assertEqual(ctx.exception.code, expected_code)

        # 2) Suspend inside match scrutinee violates @no_suspend
        scrutinee_suspend = """
        package web.c3
        fn fetch_mode() -> i64 {
            let _x = fetch_text("https://example.test")
            return 1
        }
        @no_suspend
        pub fn check_scrutinee() -> i64 {
            match fetch_mode() {
                _ => { return 0 },
            }
            return 0
        }
        """
        with self.assertRaises(c3.EsmCompileError) as ctx:
            c3.verify_c3_host_and_async_contracts(scrutinee_suspend, "browser_main")
        self.assertEqual(ctx.exception.code, "KC3_0001")

        # 3) Allocation inside match arm violates @no_alloc
        match_arm_alloc = """
        package web.c3
        pub struct Boxed { pub v: i64 }
        pub enum Branch { Keep, Alloc }
        @no_alloc
        pub fn run_arm_alloc(b: Branch) -> i64 {
            match b {
                .Keep => { return 1 },
                .Alloc => {
                    let _box = Boxed { v: 7 }
                    return 2
                },
            }
            return 0
        }
        """
        with self.assertRaises(c3.EsmCompileError) as ctx:
            c3.verify_c3_host_and_async_contracts(match_arm_alloc, "browser_main")
        self.assertEqual(ctx.exception.code, "KC3_0002")

        # 4) Allocation inside match scrutinee violates @no_alloc
        match_scrutinee_alloc = """
        package web.c3
        @no_alloc
        pub fn run_scrutinee_alloc() -> i64 {
            match Ok(1) {
                .Ok(v) => { return v },
                _ => { return 0 },
            }
            return 0
        }
        """
        with self.assertRaises(c3.EsmCompileError) as ctx:
            c3.verify_c3_host_and_async_contracts(match_scrutinee_alloc, "browser_main")
        self.assertEqual(ctx.exception.code, "KC3_0002")

        # 5) Multi-hop cross-function allocation propagation (fixed-point)
        transitive_alloc = """
        package web.c3
        pub struct Node { pub v: i64 }
        fn alloc_leaf(x: i64) -> Node {
            return Node { v: x }
        }
        fn alloc_mid(x: i64) -> i64 {
            let _n = alloc_leaf(x)
            return x
        }
        @no_alloc
        pub fn hot_caller(x: i64) -> i64 {
            return alloc_mid(x)
        }
        """
        with self.assertRaises(c3.EsmCompileError) as ctx:
            c3.verify_c3_host_and_async_contracts(transitive_alloc, "browser_main")
        self.assertEqual(ctx.exception.code, "KC3_0002")

        # 6) Transitive suspend still violates @no_alloc because Promises allocate
        transitive_suspend_no_alloc = """
        package web.c3
        fn io_leaf() -> i64 {
            let _x = sleep_ms(1)
            return 1
        }
        fn io_mid() -> i64 {
            return io_leaf()
        }
        @no_alloc
        pub fn strict_pure() -> i64 {
            return io_mid()
        }
        """
        with self.assertRaises(c3.EsmCompileError) as ctx:
            c3.verify_c3_host_and_async_contracts(transitive_suspend_no_alloc, "browser_main")
        self.assertEqual(ctx.exception.code, "KC3_0002")

        # 7) Pure match under @no_suspend + @no_alloc succeeds
        pure_match = """
        package web.c3
        pub enum Tag { A, B }
        @no_suspend
        @no_alloc
        pub fn pure_dispatch(t: Tag, x: i64) -> i64 {
            match t {
                .A => { return x + 1 },
                .B => { return x - 1 },
            }
            return x
        }
        """
        report = c3.verify_c3_host_and_async_contracts(pure_match, "browser_main")
        self.assertEqual(report["functions"], [{"fn": "pure_dispatch", "may_suspend": False, "allocates": False}])

    def test_closure_iife_indirect_enum_alloc_and_inline_annotations(self) -> None:
        # 1) Local closure calling sleep_ms must trigger @no_suspend / @no_alloc / @temp_ro_across_await
        for ann, expected_code in (
            ("@no_suspend", "KC3_0001"),
            ("@no_alloc", "KC3_0002"),
            ("@temp_ro_across_await", "KC3_0003"),
        ):
            local_closure_src = f"""
            package web.c3
            fn helper_thunk() -> i64 {{
                let th = || -> i64 {{
                    let _x = sleep_ms(5)
                    return 1
                }}
                return th()
            }}
            {ann}
            pub fn caller() -> i64 {{
                return helper_thunk()
            }}
            """
            with self.assertRaises(c3.EsmCompileError) as ctx:
                c3.verify_c3_host_and_async_contracts(local_closure_src, "browser_main")
            self.assertEqual(ctx.exception.code, expected_code)

        # 2) IIFE calling sleep_ms must trigger @no_suspend / @no_alloc / @temp_ro_across_await
        for ann, expected_code in (
            ("@no_suspend", "KC3_0001"),
            ("@no_alloc", "KC3_0002"),
            ("@temp_ro_across_await", "KC3_0003"),
        ):
            iife_src = f"""
            package web.c3
            {ann}
            pub fn caller() -> i64 {{
                return (|| -> i64 {{
                    let _x = sleep_ms(5)
                    return 1
                }})()
            }}
            """
            with self.assertRaises(c3.EsmCompileError) as ctx:
                c3.verify_c3_host_and_async_contracts(iife_src, "browser_main")
            self.assertEqual(ctx.exception.code, expected_code)

        # 3) Indirect call via function parameter fails closed for @no_suspend and @no_alloc
        for ann, expected_code in (("@no_suspend", "KC3_0001"), ("@no_alloc", "KC3_0002")):
            indirect_src = f"""
            package web.c3
            {ann}
            pub fn run_cb(cb: fn() -> i64) -> i64 {{
                return cb()
            }}
            """
            with self.assertRaises(c3.EsmCompileError) as ctx:
                c3.verify_c3_host_and_async_contracts(indirect_src, "browser_main")
            self.assertEqual(ctx.exception.code, expected_code)

        # 4) Custom enum construction (payload & unit) and allocating methods violate @no_alloc
        alloc_cases = [
            (
                "enum_payload",
                """
                package web.c3
                pub enum Msg { Data(i64), Empty }
                @no_alloc
                pub fn make_msg(x: i64) -> Msg {
                    return Msg.Data(x)
                }
                """,
            ),
            (
                "enum_unit",
                """
                package web.c3
                pub enum Msg { Data(i64), Empty }
                @no_alloc
                pub fn make_empty() -> Msg {
                    return Msg.Empty
                }
                """,
            ),
            (
                "vec_push",
                """
                package web.c3
                @no_alloc
                pub fn push_item(mut v: Vec[i64], x: i64) -> i64 {
                    v.push(x)
                    return x
                }
                """,
            ),
            (
                "utf8_slice",
                """
                package web.c3
                @no_alloc
                pub fn slice_str(s: String) -> String {
                    return s.utf8_slice(0, 1)
                }
                """,
            ),
            (
                "vec_get",
                """
                package web.c3
                @no_alloc
                pub fn get_item(v: Vec[i64]) -> i64 {
                    return v.get(0)
                }
                """,
            ),
        ]
        for label, src_case in alloc_cases:
            with self.assertRaises(c3.EsmCompileError, msg=f"Case {label} must reject @no_alloc") as ctx:
                c3.verify_c3_host_and_async_contracts(src_case, "browser_main")
            self.assertEqual(ctx.exception.code, "KC3_0002", f"Case {label} expected KC3_0002")

        # 5) Same-line annotations preserve function signature and enforce contracts
        inline_bad = """
        package web.c3
        @no_suspend pub fn inline_bad() -> i64 {
            let _x = sleep_ms(1)
            return 1
        }
        """
        with self.assertRaises(c3.EsmCompileError) as ctx_ib:
            c3.verify_c3_host_and_async_contracts(inline_bad, "browser_main")
        self.assertEqual(ctx_ib.exception.code, "KC3_0001")

        inline_ok = """
        package web.c3
        @no_suspend @no_alloc pub fn inline_pure(x: i64) -> i64 {
            return x + 1
        }
        """
        rep = c3.verify_c3_host_and_async_contracts(inline_ok, "browser_main")
        self.assertEqual(rep["functions"], [{"fn": "inline_pure", "may_suspend": False, "allocates": False}])


if __name__ == "__main__":
    unittest.main()
