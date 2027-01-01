# verify_cmd: bash tests/verify/vt_stackless_spawn/verify.sh
"""Run with KOVA_BIN pointing to the compiler under test."""

import os
from pathlib import Path
import re
import subprocess
import tempfile
import unittest


HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
KOVA = Path(os.environ.get("KOVA_BIN", ROOT / "build-mac-rel/kova")).resolve()


class StacklessSpawn(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.work = Path(tmp.name)

    def kova(self, *args, reject=False, **env):
        log = self.work / "compiler.log"
        with log.open("w", encoding="utf-8", newline="\n") as output:
            result = subprocess.run(
                [KOVA, *args], cwd=ROOT, timeout=300,
                env={**os.environ, "KOVA_SOURCE_ROOT": str(ROOT),
                     "KOVA_STD_DIR": str(ROOT / "std"), "KOVA_CGU_JOBS": "2",
                     "KOVA_NO_CACHE": "1", "KOVA_CORO_MODE": "", **env},
                stdout=output, stderr=subprocess.STDOUT, check=False,
            )
        text = log.read_text(encoding="utf-8", errors="replace")
        if (result.returncode != 0) != reject:
            self.fail(f"{args} exited {result.returncode}\n" + "\n".join(text.splitlines()[-80:]))
        return text

    def ir(self, source):
        llvm = self.work / "module.ll"
        cbpir = self.work / "module.cbpir"
        self.kova("build", source, "--emit-llvm", f"--emit-cbpir={cbpir}", "-o", llvm)
        data = cbpir.read_bytes()
        self.assertTrue(data.startswith(b"CBPR"))
        self.assertNotIn(b"__spawn_native", data)
        text = llvm.read_text(encoding="utf-8")
        self.assertNotIn("__spawn_native", text)
        self.assertNotIn("keel_vthread_spawn_native", text)
        return text, data

    def test_typed_admission(self):
        llvm, data = self.ir(HERE / "ownership/main.kova")
        self.assertIn(b"$sl_vinit", data)
        submit = llvm.split("@kova_fn_submit_mutable(", 1)[1].split("\n}", 1)[0]
        self.assertIn("call ptr @keel_arena_alloc(", submit)
        self.assertRegex(submit, r"call .*TaskScope\.__spawn_owned\(")
        for owner in ("TaskMgr", "TaskScope", "LimitMgr"):
            with self.subTest(owner=owner):
                method = owner + ".__spawn_stackless"
                self.assertIn(method.encode(), data)
                self.assertRegex(llvm, rf"call .*{re.escape(method)}\(.*\$sl_vinit")
        self.assertRegex(llvm, r"call .*TaskMgr\.__spawn_stackless\(.*\$sl_sync_thunk")

    def test_scheduler_entries(self):
        llvm, _ = self.ir(ROOT / "std/task/task.kova")
        self.assertIn("call i32 @keel_vthread_spawn_stackless_frame(", llvm)
        self.assertIn("call i32 @keel_vscope_spawn_stackless(", llvm)
        self.assertIn("run_task$sl_vinit", llvm)
        resume = llvm.split('run_task$sl_resume"(', 1)[1].split("\n}", 1)[0]
        self.assertRegex(resume, r'call ptr %\d+\(ptr %\d+, ptr %"\$ctx\.1", ptr null\)')

    def test_admission_ownership(self):
        lines = self.kova("run", HERE / "ownership/main.kova").splitlines()
        self.assertCountEqual([line for line in lines if line.startswith("drop ")],
                              [f"drop {i}" for i in range(1, 13)])
        self.assertLess(lines.index("queued 8"), lines.index("drop 8"))
        self.assertLess(lines.index("queued 10"), lines.index("drop 10"))
        self.assertLess(lines.index("drop 12"), lines.index("queued 10"))
        for i in (2, 4, 6, 7, 11):
            self.assertLess(lines.index(f"drop {i}"), lines.index(f"rejected {i}"))

    def test_forwarded_scope_body_can_park(self):
        log = self.kova("run", HERE / "forward/main.kova")
        self.assertEqual(log.splitlines().count("resumed"), 1)

    def test_http_peer(self):
        llvm, _ = self.ir(HERE / "http/main.kova")
        self.assertRegex(llvm, r"define .*http_admit_peers_fd.*\$sl_resume")
        self.assertRegex(llvm, r"call .*TaskScope\.__spawn_stackless\(.*\$sl_vinit")
        self.assertRegex(llvm, r'call ptr .*http_serve_peer.*\$sl_init"\(ptr %"\$ctx')

    def test_provider_callback_abi(self):
        llvm, _ = self.ir(HERE / "provider/provider.kova")
        # The local increment closure captures nothing. Only the incoming
        # suspending callback below takes an environment and task context.
        self.assertRegex(llvm, r'call i64 @".*__\$closure_fn_\d+"\(i64 %\d+\)')
        self.assertNotIn("$sl_vinit", llvm)
        self.assertRegex(llvm, r'call ptr %\d+\(ptr %\d+, ptr %"\$ctx\.1", i64 .*ptr ')
        log = self.kova("run", HERE / "consumer/main.kova")
        self.assertEqual(log.splitlines().count("provider resumed"), 1)

    def test_capability_weakening(self):
        source = HERE / "weakening/main.kova"
        llvm, _ = self.ir(source)
        self.assertIn("twice$sl_sync_thunk", llvm)
        self.assertRegex(llvm, r'call ptr %\d+\(ptr %\d+, ptr %"\$ctx\.1", i64 .*ptr ')
        self.kova("run", source)

    def test_indirect_and_known_calls(self):
        source = HERE / "callbacks/main.kova"
        self.kova("run", source)
        llvm, _ = self.ir(source)
        self.assertRegex(llvm, r'call i64 @"kova_fn_(?:\$local\$\d+__)?\$closure_fn_\d+"\(ptr .*i64 3\)')
        self.assertRegex(llvm, r'call ptr %\d+\(ptr %\d+, ptr %"\$ctx\.1", i64 .*ptr ')

    def test_zero_suspend_callee_elision(self):
        source = HERE / "elision/main.kova"
        llvm, data = self.ir(source)

        def body(name):
            match = re.search(rf'^define [^\n]*__{re.escape(name)}"?\(.*?^}}', llvm, re.M | re.S)
            self.assertIsNotNone(match, name)
            return match.group()

        for name in ("known_cb", "known_cb2", "no_suspend_leaf"):
            with self.subTest(name=name):
                self.assertNotIn(f"{name}$sl_init", llvm)
                self.assertNotIn(f"{name}$sl_resume", llvm)
                self.assertNotIn(f"{name}$sl_destroy", llvm)
                self.assertNotIn(f"{name}$sl_init".encode(), data)
                symbol = body(name)
                self.assertNotIn("keel_task_frame_alloc", symbol)
                self.assertNotIn("keel_sl_block_on_frame", symbol)

        resume = body("coro$sl_resume")
        self.assertRegex(resume, r'call i64 @kova_fn_[A-Za-z0-9_]*__known_cb\(i64 ')
        self.assertRegex(resume, r'call i64 @kova_fn_[A-Za-z0-9_]*__known_cb2\(i64 ')
        self.assertRegex(resume, r'call i64 @kova_fn_[A-Za-z0-9_]*__no_suspend_leaf\(i64 ')
        self.assertNotIn("known_cb$sl_init", resume)
        self.assertNotIn("known_cb2$sl_init", resume)

        # Genuinely suspending and unknown/indirect callees keep the stackless path.
        self.assertRegex(resume, r'__store\$sl_init(?:_in_place)?"')
        self.assertIn('__store$sl_resume"', llvm)
        self.assertIn('__susp_fn$sl_init', llvm)
        self.assertIn('__susp_fn$sl_resume"', llvm)

        log = self.kova("run", source)
        self.assertIn("elision ok", log)

    def test_mut_trait_sync_vinit(self):
        source = HERE / "mut_trait/main.kova"
        llvm, _ = self.ir(source)
        self.assertIn("BigAcc.add$sl_sync_thunk", llvm)
        self.assertIn('BigAcc.add$sl_sync_thunk"(ptr %self', llvm)
        self.assertIn("SuspAcc.add$sl_vinit", llvm)
        log = self.kova("run", source)
        self.assertIn("mut_trait ok", log)

    def test_non_hook_substring_extern_not_suspending(self):
        source = self.work / "fake_yield.kova"
        source.write_text(
            'package tests.verify.vt_stackless_spawn.fake_yield\n'
            'extern "C" fn fake_coro_yield_helper(x: i64) -> i64\n'
            'pub fn wrap(x: i64) -> i64 { return unsafe { fake_coro_yield_helper(x) } }\n'
            'fn main() {}\n',
            encoding="utf-8",
        )
        llvm, data = self.ir(source)
        self.assertNotIn("wrap$sl_init", llvm)
        self.assertNotIn("fake_coro_yield_helper$sl_init", llvm)
        self.assertNotIn(b"wrap$sl_init", data)

    def test_retired_mode(self):
        source = HERE / "callbacks/main.kova"
        flag = self.kova("build", source, "--coro-mode=stackful", reject=True)
        self.assertIn("only stackless", flag)
        env = self.kova("check", source, reject=True, KOVA_CORO_MODE="stackful")
        self.assertIn("invalid KOVA_CORO_MODE", env)

    def test_task_units(self):
        task = ROOT / "tests/std_units/task"
        # The package test runner discovers all sibling @test declarations.
        log = self.kova("test", task / "spawn_once_test.kova")
        for case in ("test_task_mgr_spawn_once_unique_capture",
                     "test_limit_mgr_spawn_overloaded_releases_lease_and_destroys",
                     "kov2161_fixed_mode_ignores_rtt_and_drops"):
            self.assertIn("[PASS] " + case, log)
        for source in sorted(task.glob("*.kova")):
            if "fn main(" in source.read_text(encoding="utf-8"):
                self.kova("run", source)


if __name__ == "__main__":
    unittest.main()
