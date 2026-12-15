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


if __name__ == "__main__":
    unittest.main()
