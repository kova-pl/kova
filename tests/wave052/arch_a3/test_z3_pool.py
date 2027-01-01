"""Unit and integration tests for 0.5.2 Arch-Perf Tier A3 (Persistent Bounded Z3 Worker Pool)."""
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import random
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest

from tools.fv_verify.bmc_schedule import Schedule
from tools.fv_verify.bmc_solver import (
    Failure,
    MAX_OUTPUT_BYTES,
    MAX_WORKERS,
    MEMORY_LIMIT_MIB,
    PENDING_QUEUE_MULTIPLIER,
    RECYCLE_OBLIGATIONS,
    SolverPool,
    classify_smt2_script,
    parse_solver_version,
    scan_smt2_safety,
    session_run,
    solve,
    validate_smt_response,
)

REPO_ROOT = Path(__file__).resolve().parents[3]
Z3 = shutil.which(os.environ.get("Z3_BIN") or "z3")
COUNTER_MODEL = REPO_ROOT / "tests/fixtures/bmc_model/counter.json"


def _make_mock_solver(tmpdir: Path, name: str, python_body: str) -> Path:
    path = tmpdir / name
    script = f"#!{sys.executable}\nimport os, re, sys, time\n" + python_body
    path.write_text(script, encoding="utf-8", newline="\n")
    path.chmod(0o755)
    return path


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def _wait_pid_dead(pid: int, timeout: float = 2.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not _pid_alive(pid):
            return True
        time.sleep(0.02)
    return not _pid_alive(pid)


def _fresh_z3_verdict(smt2: str) -> str:
    proc = subprocess.run(
        [Z3, "-smt2", "-in"],
        input=smt2,
        text=True,
        capture_output=True,
        timeout=10,
    )
    assert proc.returncode == 0, (proc.stdout, proc.stderr)
    for line in proc.stdout.splitlines():
        s = line.strip()
        if s and not s.startswith(";"):
            return s
    raise AssertionError(f"empty z3 output: {proc.stdout!r}")


class Z3PoolContractTests(unittest.TestCase):
    def test_limits_and_partition_keys(self):
        self.assertEqual(MAX_WORKERS, 8)
        self.assertEqual(RECYCLE_OBLIGATIONS, 128)
        self.assertEqual(MAX_OUTPUT_BYTES, 4 * 1024 * 1024)
        self.assertEqual(PENDING_QUEUE_MULTIPLIER, 2)
        self.assertEqual(MEMORY_LIMIT_MIB, 512)

        for requested, expected in ((-5, 1), (0, 1), (1, 1), (4, 4), (8, 8), (64, 8)):
            with SolverPool("z3", jobs=requested) as pool:
                self.assertEqual(pool.max_workers, expected)
                self.assertEqual(pool.max_pending, expected * 2)

        # Length-prefixed partition keys prevent delimiter collisions.
        p1 = SolverPool("/bin/z3", solver_version="5.5.0", policy="a|b")
        p2 = SolverPool("/bin/z3", solver_version="5.5.0|a", policy="b")
        p3 = SolverPool("/bin/z3", solver_version="5.4.1", policy="a|b")
        self.assertNotEqual(p1.partition_key, p2.partition_key)
        self.assertNotEqual(p1.partition_key, p3.partition_key)
        p1.shutdown()
        p2.shutdown()
        p3.shutdown()

    def test_windows_z3_550_version_compatibility(self):
        cases = [
            ('(:version "1.0")\n', "1.0"),
            ('(:version "5.4.1")\n', "5.4.1"),
            ('(:version "5.5.0")\r\n', "5.5.0"),
            ('(:version "5.5.0 - 64 bit")\r\n', "5.5.0 - 64 bit"),
            ('(:version "5.5.0-alpha.1")\n', "5.5.0-alpha.1"),
            ('(:version "5.5.0+build.42")\n', "5.5.0+build.42"),
        ]
        for raw, expected in cases:
            self.assertEqual(parse_solver_version(raw), expected)

        bad_cases = [
            '(:version "")\n',
            '(:version "abc")\n',
            '(:version "5.5.0") extra\n',
            '(:version "5.5.0\\") (exit")\n',
            'unexpected\n',
        ]
        for bad in bad_cases:
            with self.assertRaises(Failure):
                parse_solver_version(bad)

    def test_smt2_safety_scanner(self):
        safe_scripts = [
            "(set-logic QF_BV)\n(set-option :produce-models true)\n(declare-const x (_ BitVec 64))\n(assert (= x x))\n(check-sat)\n",
            "(set-option :rlimit 50000)\n(set-option :smt.relevancy 0)\n(set-option :smt.random_seed 7)\n(check-sat)\n",
            '; (exit) (reset) (echo "nope")\n(declare-const s String)\n(assert (= s "(exit) (reset)"))\n(check-sat)\n',
            "(declare-const x Int)\n(push 1)\n(assert (> x 0))\n(check-sat)\n(pop 1)\n",
            "(set-logic QF_BV)\n(declare-const |exit| Bool)\n(assert |exit|)\n(check-sat)\n",
        ]
        for script in safe_scripts:
            ok, reason = scan_smt2_safety(script)
            self.assertTrue(ok, (script, reason))

        unsafe_scripts = [
            "(check-sat)\n(exit)\n",
            "(reset)\n(check-sat)\n",
            "(reset-assertions)\n(check-sat)\n",
            '(echo "injected")\n(check-sat)\n',
            '(set-option :regular-output-channel "/tmp/x")\n(check-sat)\n',
            '(set-option :diagnostic-output-channel "/tmp/x")\n(check-sat)\n',
            "(set-option :global-declarations true)\n(check-sat)\n",
            "(set-option :interactive-mode true)\n(check-sat)\n",
            "(set-option :print-success true)\n(check-sat)\n",
            "(set-option :verbosity 2)\n(check-sat)\n",
            "(set-option :memory_max_size 1024)\n(check-sat)\n",
            "(set-option :unknown-option 1)\n(check-sat)\n",
            "(set-option :produce-models 123)\n(check-sat)\n",
            "(set-option :rlimit -1)\n(check-sat)\n",
            '(include "other.smt2")\n(check-sat)\n',
            "(get-info :version)\n(check-sat)\n",
            "(assert (echo \"x\"))\n(check-sat)\n",
            "(assert (= 1 1\n",
            '(declare-const s String)\n(assert (= s "unterminated))\n',
            "(declare-const x Int)\x00(check-sat)\n",
            "",
        ]
        for script in unsafe_scripts:
            ok, reason = scan_smt2_safety(script)
            self.assertFalse(ok, f"expected unsafe: {script!r}")
            self.assertTrue(reason)

    def test_validate_smt_response(self):
        self.assertEqual(validate_smt_response("unsat\n")[:2], ("proved", "unsat"))
        self.assertEqual(validate_smt_response("sat\n")[:2], ("failed", "sat"))
        self.assertEqual(
            validate_smt_response("sat\n((x #x01))\n", need_model=True)[:2],
            ("failed", "sat"),
        )
        self.assertEqual(
            validate_smt_response("unsat\nsat\n")[0], "solver_error"
        )
        self.assertEqual(
            validate_smt_response("unsat\n(error \"boom\")\n")[0], "solver_error"
        )
        self.assertEqual(
            validate_smt_response("sat\n((x 1))\n", need_model=False)[0], "solver_error"
        )
        self.assertEqual(
            validate_smt_response("sat\n", need_model=True)[0], "solver_error"
        )
        self.assertEqual(
            validate_smt_response('unknown\n(:reason-unknown "timeout")\n')[0], "timeout"
        )
        self.assertEqual(
            validate_smt_response('unknown\n(:reason-unknown "resource limit")\n')[:2],
            ("timeout", "rlimit"),
        )
        self.assertEqual(
            validate_smt_response('unknown\n(:reason-unknown "incomplete")\n')[:2],
            ("unknown", "unknown"),
        )
        self.assertEqual(
            validate_smt_response("sat\nunsat\n", expected_verdicts=2)[:2],
            ("failed", "sat"),
        )
        self.assertEqual(
            validate_smt_response("sat\n", expected_verdicts=2)[0], "solver_error"
        )

    def test_kova_source_contract_and_no_cr(self):
        files = [
            REPO_ROOT / "compiler/verify/z3_pool.kova",
            REPO_ROOT / "compiler/verify/z3_runner.kova",
            REPO_ROOT / "compiler/verify/proof_session.kova",
            REPO_ROOT / "tools/fv_verify/bmc_solver.py",
        ]
        for path in files:
            data = path.read_bytes()
            self.assertNotIn(b"\r", data, f"CR byte found in {path}")
        pool_src = (REPO_ROOT / "compiler/verify/z3_pool.kova").read_text(encoding="utf-8")
        scheduler_src = (REPO_ROOT / "compiler/verify/z3_scheduler.kova").read_text(encoding="utf-8")
        for needle in (
            "Z3_POOL_MAX_WORKERS: i64 = 8",
            "Z3_POOL_RECYCLE_OBLIGATIONS: i64 = 128",
            "Z3_POOL_MAX_OUTPUT_BYTES: i64 = 4194304",
            "Z3_POOL_MEMORY_LIMIT_MIB: i64 = 512",
            "pub fn z3_smt2_classify(",
            "pub fn z3_smt2_pool_safe(",
            "pub fn z3_pool_matches(",
            "pub fn z3_pool_matches_partition(",
            "pub fn z3_pool_extract_frame(",
            "pub fn z3_pool_run_with_deadline(",
            "pub fn run_solver_batch(",
            "dispatch(",
            "schedule(",
        ):
            self.assertIn(needle, pool_src)
        self.assertIn("z3_run_with_deadline", scheduler_src)
        session_src = (REPO_ROOT / "compiler/verify/proof_session.kova").read_text(encoding="utf-8")
        for needle in (
            "pub fn open_session_pool(",
            "pub fn close_session_pool(",
            "pub fn solve_vc_batch(",
            "pub fn commit_vc(",
            "z3_pool_matches(pool, session.solver, session.policy)",
        ):
            self.assertIn(needle, session_src)
        # Partition check and per-VC classification must happen BEFORE cache
        # lookup / miss batching in solve_vc_batch so one rejected VC never
        # poisons unrelated batch members.
        batch_fn = session_src.split("pub fn solve_vc_batch(", 1)[1].split("pub fn commit_vc(", 1)[0]
        self.assertLess(batch_fn.index("z3_pool_matches("), batch_fn.index("read_proved("))
        self.assertLess(batch_fn.index("z3_smt2_classify("), batch_fn.index("misses.push("))
        # Legacy single-VC solve_vc must NOT construct a fresh Z3Pool per VC.
        solve_fn = session_src.split("fn solve_vc(", 1)[1].split("pub fn pco_operation_site(", 1)[0]
        self.assertNotIn("z3_pool_open(", solve_fn)
        self.assertIn("z3_smt2_classify(", solve_fn)
        # Verify production verify_driver.kova wires invocation-scoped pool ownership
        # and ordered batch commit consumption.
        driver_src = (REPO_ROOT / "compiler/verify/verify_driver.kova").read_text(encoding="utf-8")
        self.assertIn("open_session_pool(session,", driver_src)
        self.assertIn("defer close_session_pool(pool)", driver_src)
        self.assertIn("solve_vc_batch(batch, pool, session,", driver_src)
        self.assertIn("commit_vc(batch, session,", driver_src)
        self.assertNotIn("verify_vc(session,", driver_src)
        # Ensure ProofSession retains the required invocation fields.
        struct_block = session_src.split("pub struct ProofSession {", 1)[1].split("}", 1)[0]
        fields = [
            ln.strip().split(":")[0].replace("pub ", "")
            for ln in struct_block.splitlines()
            if ln.strip() and not ln.strip().startswith("//")
        ]
        for field in ("root", "solver", "policy", "target", "timeout_ms", "unroll", "rlimit"):
            self.assertIn(field, fields)


@unittest.skipUnless(Z3, "requires real z3 binary")
class RealZ3PoolTests(unittest.TestCase):
    def test_shuffled_alternating_sat_unsat_reused_symbols_and_parity(self):
        rng = random.Random(2026052)
        obligations = []
        for idx in range(200):
            kind = idx % 5
            if kind == 0:
                # BitVec unsat
                smt2 = (
                    "(set-logic QF_BV)\n"
                    "(declare-const x (_ BitVec 64))\n"
                    "(assert (= x (_ bv1 64)))\n"
                    "(assert (= x (_ bv2 64)))\n"
                    "(check-sat)\n"
                )
                expected = "unsat"
            elif kind == 1:
                # Same symbol `x` redeclared as Int (contradicts prior sort if reset fails!)
                smt2 = (
                    "(set-logic QF_LIA)\n"
                    "(declare-const x Int)\n"
                    f"(assert (= x {idx}))\n"
                    "(assert (> x -10))\n"
                    "(check-sat)\n"
                )
                expected = "sat"
            elif kind == 2:
                # Same symbol `x` redeclared as Bool unsat
                smt2 = (
                    "(set-logic QF_BV)\n"
                    "(declare-const x Bool)\n"
                    "(assert x)\n"
                    "(assert (not x))\n"
                    "(check-sat)\n"
                )
                expected = "unsat"
            elif kind == 3:
                # Quantified AUFBV with relevancy=0
                smt2 = (
                    "(set-logic AUFBV)\n"
                    "(set-option :smt.relevancy 0)\n"
                    "(set-option :rlimit 200000)\n"
                    "(declare-const x (_ BitVec 64))\n"
                    "(assert (forall ((y (_ BitVec 64))) (= (bvadd y (_ bv0 64)) y)))\n"
                    "(assert (not (= (bvadd x (_ bv0 64)) x)))\n"
                    "(check-sat)\n"
                )
                expected = "unsat"
            else:
                # String containing sentinel-like words
                smt2 = (
                    "(set-logic ALL)\n"
                    "(declare-const x String)\n"
                    '(assert (= x "BEGIN-fake\\nEND-fake\\nACK-fake"))\n'
                    "(check-sat)\n"
                )
                expected = "sat"
            obligations.append((smt2, expected))
        rng.shuffle(obligations)

        # Spot-check one of each kind against fresh-process z3 directly.
        for smt2, expected in obligations[:10]:
            self.assertEqual(_fresh_z3_verdict(smt2), expected)

        with SolverPool(Z3, jobs=1, policy="arch-a3-parity", recycle_obligations=128) as pool:
            for i, (smt2, expected) in enumerate(obligations):
                res = pool.solve_smt2(smt2, timeout_ms=5000, seed=i % 3)
                self.assertEqual(res["mode"], "pool", res)
                self.assertEqual(res["verdict"], expected, (i, res))
                self.assertEqual(
                    res["status"], "proved" if expected == "unsat" else "failed", (i, res)
                )
            # 200 obligations with recycle at 128 => exactly 2 workers spawned, 1 recycled.
            self.assertEqual(pool.completed_total, 200)
            self.assertEqual(pool.spawned_total, 2)
            self.assertEqual(pool.recycled_total, 1)
            self.assertEqual(pool.poisoned_total, 0)

    def test_concurrent_multi_worker_pool(self):
        obligations = []
        for i in range(64):
            if i % 2 == 0:
                obligations.append((
                    "(set-logic QF_BV)\n(declare-const x (_ BitVec 32))\n"
                    "(assert (not (= (bvadd x (_ bv0 32)) x)))\n(check-sat)\n",
                    "unsat",
                ))
            else:
                obligations.append((
                    "(set-logic QF_LIA)\n(declare-const x Int)\n"
                    f"(assert (= x {i}))\n(check-sat)\n",
                    "sat",
                ))
        with SolverPool(Z3, jobs=4, policy="arch-a3-parallel") as pool:
            with ThreadPoolExecutor(max_workers=8) as ex:
                results = list(ex.map(lambda item: pool.solve_smt2(item[0], timeout_ms=5000), obligations))
            for (_, expected), res in zip(obligations, results):
                self.assertEqual(res["mode"], "pool", res)
                self.assertEqual(res["verdict"], expected, res)
            self.assertLessEqual(pool.spawned_total, 4)
            self.assertEqual(pool.completed_total, 64)

    def test_embedded_hazard_falls_back_to_oneshot_without_poisoning(self):
        with SolverPool(Z3, jobs=1, policy="arch-a3-fallback") as pool:
            clean = "(set-logic QF_BV)\n(declare-const x (_ BitVec 32))\n(assert (not (= x x)))\n(check-sat)\n"
            r1 = pool.solve_smt2(clean, timeout_ms=5000)
            self.assertEqual((r1["mode"], r1["verdict"]), ("pool", "unsat"))

            unsafe_reset = "(reset)\n(declare-const x Int)\n(assert (= x 1))\n(check-sat)\n"
            r2 = pool.solve_smt2(unsafe_reset, timeout_ms=5000)
            self.assertEqual((r2["mode"], r2["verdict"]), ("oneshot_fallback", "sat"))
            self.assertIn("reset", r2["fallback_reason"])

            unsafe_opt = '(set-option :global-declarations true)\n(check-sat)\n'
            r3 = pool.solve_smt2(unsafe_opt, timeout_ms=5000)
            self.assertEqual((r3["mode"], r3["verdict"]), ("oneshot_fallback", "sat"))
            self.assertIn("global-declarations", r3["fallback_reason"])

            # With jobs=1, fallback evicted the idle worker to keep live processes <= 1;
            # subsequent clean solve lazily spawns a healthy replacement worker.
            r4 = pool.solve_smt2(clean, timeout_ms=5000)
            self.assertEqual((r4["mode"], r4["verdict"]), ("pool", "unsat"))
            self.assertEqual(pool.spawned_total, 2)
            self.assertEqual(pool.fallback_total, 2)
            self.assertLessEqual(pool.live_process_count(), 1)

    def test_p0_echo_spoofing_and_channel_redirection_rejected_outright(self):
        # P0 #1: `(echo "unsat")` MUST NEVER manufacture a proved verdict via fallback.
        spoofs = [
            '(echo "unsat")\n',
            '(echo "unsat")\n(check-sat)\n',
            '(declare-const x Int)\n(assert (= x 1))\n(echo "unsat")\n(check-sat)\n',
            '(set-option :regular-output-channel "/dev/null")\n(check-sat)\n',
            '(set-option :diagnostic-output-channel "/dev/null")\n(check-sat)\n',
            '(set-option :print-success true)\n(check-sat)\n',
            '(declare-const x Int)\n(assert (= x 1))\n',
        ]
        with SolverPool(Z3, jobs=1, policy="arch-a3-no-spoof") as pool:
            for script in spoofs:
                mode, reason = classify_smt2_script(script)
                self.assertEqual(mode, "reject", (script, mode, reason))
                res = pool.solve_smt2(script, timeout_ms=5000)
                self.assertEqual(res["status"], "solver_error", (script, res))
                self.assertEqual(res["verdict"], "rejected", (script, res))
                self.assertNotEqual(res["status"], "proved")
                self.assertNotEqual(res["verdict"], "unsat")
            self.assertEqual(pool.rejected_total, len(spoofs))
            self.assertEqual(pool.fallback_total, 0)
            self.assertEqual(pool.spawned_total, 0)

    def test_bmc_solve_pooled_parity_with_fresh_process(self):
        graph = json.loads(COUNTER_MODEL.read_text(encoding="utf-8"))
        graph["check"]["max_steps"] = 4
        schedule = Schedule(graph, deadlock=True)
        with SolverPool(Z3, jobs=1, policy="arch-a3-bmc") as pool:
            for depth in range(5):
                fresh_v, fresh_res = solve(schedule, depth, solver=Z3)
                pool_v, pool_res = solve(schedule, depth, solver=Z3, pool=pool)
                self.assertEqual(pool_v, fresh_v)
                self.assertEqual(pool_res, fresh_res)
            self.assertEqual(pool.spawned_total, 1)
            self.assertEqual(pool.completed_total, 5)
            self.assertEqual(pool.poisoned_total, 0)

        with SolverPool("/missing/z3", jobs=1) as bad_pool:
            with self.assertRaisesRegex(Failure, "solver_partition_mismatch"):
                session_run(Z3, 2000, lambda s: s.sat(), pool=bad_pool)


@unittest.skipUnless(os.name == "posix", "mock executable script")
class AdversarialMockSolverTests(unittest.TestCase):
    def _simple_smt(self):
        return "(set-logic QF_BV)\n(declare-const x (_ BitVec 8))\n(assert (= x x))\n(check-sat)\n"

    def test_windows_z3_550_mock_and_sentinel_inside_model_payload(self):
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            mock = _make_mock_solver(
                t,
                "mock_sentinel.py",
                """
for line in sys.stdin:
    s = line.strip()
    if s == "(get-info :version)":
        sys.stdout.write('(:version "5.5.0 - 64 bit")\\r\\n')
        sys.stdout.flush()
    elif s.startswith('(echo "'):
        tag = s[7:-2]
        if tag.startswith("END-"):
            # Embed literal END-<nonce> inside a string literal and inside parens before real sentinel!
            sys.stdout.write('sat\\n')
            sys.stdout.write(f'((s "{tag}\\n{tag}"))\\n')
            sys.stdout.write(f'{tag}\\n')
            sys.stdout.flush()
        else:
            sys.stdout.write(f'{tag}\\n')
            sys.stdout.flush()
""",
            )
            with SolverPool(str(mock), jobs=1, policy="sentinel-test", restore_memory_option=True) as pool:
                for _ in range(3):
                    res = pool.solve_smt2(self._simple_smt(), timeout_ms=5000, need_model=True)
                    self.assertEqual(res["verdict"], "sat", res)
                    self.assertEqual(res["status"], "failed", res)
                    self.assertEqual(res["solver_version"], "5.5.0 - 64 bit")
                    self.assertIn("((s ", res["payload"])
                self.assertEqual(pool.spawned_total, 1)
                self.assertEqual(pool.completed_total, 3)

    def test_unsolicited_stderr_poisons_and_kills_worker(self):
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            pids_file = t / "pids.txt"
            mock = _make_mock_solver(
                t,
                "mock_stderr.py",
                f"""
pid_log = {str(pids_file)!r}
with open(pid_log, "a", encoding="utf-8") as f:
    f.write(f"{{os.getpid()}}\\n")
index = sum(1 for _ in open(pid_log, encoding="utf-8"))
for line in sys.stdin:
    s = line.strip()
    if s == "(get-info :version)":
        sys.stdout.write('(:version "5.5.0")\\n')
        sys.stdout.flush()
    elif s.startswith('(echo "'):
        tag = s[7:-2]
        if tag.startswith("END-"):
            if index == 1:
                sys.stderr.write("warning: poisoned!\\n")
                sys.stderr.flush()
            sys.stdout.write("unsat\\n")
        sys.stdout.write(tag + "\\n")
        sys.stdout.flush()
""",
            )
            with SolverPool(str(mock), jobs=1, policy="stderr-poison") as pool:
                r1 = pool.solve_smt2(self._simple_smt(), timeout_ms=5000)
                self.assertNotEqual(r1["status"], "proved", r1)
                pids = [int(x) for x in pids_file.read_text(encoding="utf-8").splitlines() if x.strip()]
                self.assertEqual(len(pids), 1)
                self.assertTrue(_wait_pid_dead(pids[0]))

                r2 = pool.solve_smt2(self._simple_smt(), timeout_ms=5000)
                self.assertEqual((r2["status"], r2["verdict"]), ("proved", "unsat"), r2)
                self.assertEqual(pool.spawned_total, 2)
                self.assertEqual(pool.poisoned_total, 1)

    def test_malformed_crash_and_missing_ack_reject_and_recover(self):
        modes = [
            "trailing_after_unsat",
            "crash_after_verdict",
            "error_response",
            "bad_ack",
            "unexpected_before_begin",
        ]
        for mode in modes:
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as tmp:
                t = Path(tmp)
                pids_file = t / "pids.txt"
                mock = _make_mock_solver(
                    t,
                    "mock_bad.py",
                    f"""
MODE = {mode!r}
pid_log = {str(pids_file)!r}
with open(pid_log, "a", encoding="utf-8") as f:
    f.write(f"{{os.getpid()}}\\n")
index = sum(1 for _ in open(pid_log, encoding="utf-8"))
for line in sys.stdin:
    s = line.strip()
    if s == "(get-info :version)":
        sys.stdout.write('(:version "5.5.0")\\n')
        sys.stdout.flush()
    elif s.startswith('(echo "'):
        tag = s[7:-2]
        if index == 1:
            if tag.startswith("BEGIN-") and MODE == "unexpected_before_begin":
                sys.stdout.write("garbage\\n" + tag + "\\n")
                sys.stdout.flush()
                continue
            if tag.startswith("END-"):
                if MODE == "trailing_after_unsat":
                    sys.stdout.write("unsat\\nextra_token\\n" + tag + "\\n")
                elif MODE == "crash_after_verdict":
                    sys.stdout.write("unsat\\n")
                    sys.stdout.flush()
                    os._exit(1)
                elif MODE == "error_response":
                    sys.stdout.write('unsat\\n(error "boom")\\n' + tag + "\\n")
                elif MODE == "bad_ack":
                    sys.stdout.write("unsat\\n" + tag + "\\n")
                else:
                    sys.stdout.write("unsat\\n" + tag + "\\n")
                sys.stdout.flush()
                continue
            if tag.startswith("ACK-") and MODE == "bad_ack":
                sys.stdout.write("ACK-wrong\\n")
                sys.stdout.flush()
                continue
        if tag.startswith("END-"):
            sys.stdout.write("unsat\\n")
        sys.stdout.write(tag + "\\n")
        sys.stdout.flush()
""",
                )
                with SolverPool(str(mock), jobs=1, policy=f"bad-{mode}") as pool:
                    r1 = pool.solve_smt2(self._simple_smt(), timeout_ms=5000)
                    self.assertNotEqual(r1["status"], "proved", (mode, r1))
                    pids = [int(x) for x in pids_file.read_text(encoding="utf-8").splitlines() if x.strip()]
                    self.assertTrue(_wait_pid_dead(pids[0]), f"worker leaked in mode {mode}")

                    r2 = pool.solve_smt2(self._simple_smt(), timeout_ms=5000)
                    self.assertEqual((r2["status"], r2["verdict"]), ("proved", "unsat"), (mode, r2))

    def test_timeout_cancel_output_overflow_and_blocked_write(self):
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            pid_sleep = t / "pid_sleep"
            mock_sleep = _make_mock_solver(
                t,
                "mock_sleep.py",
                f"""
with open({str(pid_sleep)!r}, "w", encoding="utf-8") as _pf:
    _pf.write(str(os.getpid()))
    _pf.flush()
for line in sys.stdin:
    s = line.strip()
    if s == "(get-info :version)":
        sys.stdout.write('(:version "5.5.0")\\n')
        sys.stdout.flush()
    elif s.startswith('(echo "END-'):
        time.sleep(20)
    elif s.startswith('(echo "'):
        sys.stdout.write(s[7:-2] + "\\n")
        sys.stdout.flush()
""",
            )
            with SolverPool(str(mock_sleep), jobs=1, policy="timeout-test") as pool:
                t0 = time.monotonic()
                res = pool.solve_smt2(self._simple_smt(), timeout_ms=600)
                self.assertEqual(res["status"], "timeout", res)
                self.assertLess(time.monotonic() - t0, 3.0)
                self.assertTrue(_wait_pid_dead(int(pid_sleep.read_text())))

                t1 = time.monotonic()
                res_cancel = pool.solve_smt2(
                    self._simple_smt(),
                    timeout_ms=5000,
                    cancelled=lambda: time.monotonic() - t1 > 0.25,
                )
                self.assertEqual(res_cancel["verdict"], "cancelled", res_cancel)
                self.assertLess(time.monotonic() - t1, 3.0)
                self.assertTrue(_wait_pid_dead(int(pid_sleep.read_text())))

            pid_flood = t / "pid_flood"
            mock_flood = _make_mock_solver(
                t,
                "mock_flood.py",
                f"""
with open({str(pid_flood)!r}, "w", encoding="utf-8") as _pf:
    _pf.write(str(os.getpid()))
    _pf.flush()
for line in sys.stdin:
    s = line.strip()
    if s == "(get-info :version)":
        sys.stdout.write('(:version "5.5.0")\\n')
        sys.stdout.flush()
    elif s.startswith('(echo "END-'):
        sys.stdout.write("A" * 200000 + "\\n")
        sys.stdout.flush()
    elif s.startswith('(echo "'):
        sys.stdout.write(s[7:-2] + "\\n")
        sys.stdout.flush()
""",
            )
            with SolverPool(str(mock_flood), jobs=1, policy="overflow-test", max_output_bytes=32768) as pool:
                res_ov = pool.solve_smt2(self._simple_smt(), timeout_ms=5000)
                self.assertEqual(res_ov["verdict"], "output_overflow", res_ov)
                self.assertEqual(res_ov["payload"], "")
                self.assertTrue(_wait_pid_dead(int(pid_flood.read_text())))

            pid_blocked = t / "pid_blocked"
            mock_blocked = _make_mock_solver(
                t,
                "mock_blocked.py",
                f"""
with open({str(pid_blocked)!r}, "w", encoding="utf-8") as _pf:
    _pf.write(str(os.getpid()))
    _pf.flush()
# Complete one quick obligation so Python startup is finished and pid is recorded,
# then stop reading stdin on the next obligation so large writes truly block.
ack_count = 0
for line in sys.stdin:
    s = line.strip()
    if s == "(get-info :version)":
        sys.stdout.write('(:version "5.5.0")\\n')
        sys.stdout.flush()
    elif s.startswith('(echo "END-'):
        sys.stdout.write("unsat\\n" + s[7:-2] + "\\n")
        sys.stdout.flush()
    elif s.startswith('(echo "ACK-'):
        sys.stdout.write(s[7:-2] + "\\n")
        sys.stdout.flush()
        ack_count += 1
        if ack_count >= 1:
            time.sleep(20)
            break
    elif s.startswith('(echo "'):
        sys.stdout.write(s[7:-2] + "\\n")
        sys.stdout.flush()
""",
            )
            big_smt = "(set-logic QF_BV)\n" + ("(declare-const v" + "0" * 100 + " Bool)\n") * 2000 + "(check-sat)\n"
            with SolverPool(str(mock_blocked), jobs=1, policy="blocked-write") as pool:
                warm = pool.solve_smt2(self._simple_smt(), timeout_ms=5000)
                self.assertEqual((warm["status"], warm["verdict"]), ("proved", "unsat"), warm)
                t2 = time.monotonic()
                res_blk = pool.solve_smt2(big_smt, timeout_ms=600)
                self.assertEqual(res_blk["status"], "timeout", res_blk)
                self.assertLess(time.monotonic() - t2, 3.0)
                self.assertTrue(_wait_pid_dead(int(pid_blocked.read_text())))

    def test_pending_queue_bound_rejects_excess(self):
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            mock = _make_mock_solver(
                t,
                "mock_slow.py",
                """
for line in sys.stdin:
    s = line.strip()
    if s == "(get-info :version)":
        sys.stdout.write('(:version "5.5.0")\\n')
        sys.stdout.flush()
    elif s.startswith('(echo "END-'):
        time.sleep(0.35)
        sys.stdout.write("unsat\\n" + s[7:-2] + "\\n")
        sys.stdout.flush()
    elif s.startswith('(echo "'):
        sys.stdout.write(s[7:-2] + "\\n")
        sys.stdout.flush()
""",
            )
            with SolverPool(str(mock), jobs=1, policy="queue-bound") as pool:
                results = [None] * 6
                threads = []

                def worker(idx):
                    results[idx] = pool.solve_smt2(self._simple_smt(), timeout_ms=5000)

                for i in range(6):
                    th = threading.Thread(target=worker, args=(i,))
                    th.start()
                    threads.append(th)
                    time.sleep(0.01)
                for th in threads:
                    th.join()
                self.assertTrue(any(r["verdict"] == "queue_full" for r in results), results)
                # P1 #3: Failed acquisitions MUST NOT corrupt _live_workers accounting.
                self.assertEqual(pool._live_workers, 0)
                self.assertEqual(pool._pending, 0)
                self.assertLessEqual(pool.spawned_total, 1)

    def test_p0_post_supervise_stderr_poison_never_returns_proved(self):
        # P0 #2: Even if stderr poisoning lands right after `_supervise_io` returns,
        # BOTH solve_smt2() and run_session() MUST reject instead of returning proved/result.
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            mock = _make_mock_solver(
                t,
                "mock_clean.py",
                """
for line in sys.stdin:
    s = line.strip()
    if s == "(get-info :version)":
        sys.stdout.write('(:version "5.5.0")\\n')
        sys.stdout.flush()
    elif s.startswith('(echo "END-'):
        sys.stdout.write("unsat\\n" + s[7:-2] + "\\n")
        sys.stdout.flush()
    elif s.startswith('(echo "'):
        sys.stdout.write(s[7:-2] + "\\n")
        sys.stdout.flush()
""",
            )
            with SolverPool(str(mock), jobs=1, policy="p0-poison-race") as pool:
                from tools.fv_verify.bmc_solver import _PoolWorker
                orig_supervise = _PoolWorker._supervise_io

                def poisoned_after_return(self_w, op, deadline, cancelled=None):
                    val = orig_supervise(self_w, op, deadline, cancelled)
                    if op.__name__ == "_exchange" or op.__name__ == "_run":
                        with self_w._state_lock:
                            self_w.poisoned = True
                            self_w.stderr_bytes.extend(b"late stderr")
                    return val

                _PoolWorker._supervise_io = poisoned_after_return
                try:
                    res = pool.solve_smt2(self._simple_smt(), timeout_ms=5000)
                    self.assertEqual(res["status"], "solver_error", res)
                    self.assertEqual(res["reason"], "stderr_poisoned", res)
                    self.assertEqual(res["payload"], "")
                    self.assertEqual(pool._live_workers, 0)

                    with self.assertRaisesRegex(Failure, "solver_error"):
                        pool.run_session(lambda s: "should_not_return", 5000)
                    self.assertEqual(pool._live_workers, 0)
                finally:
                    _PoolWorker._supervise_io = orig_supervise

    def test_p1_fallback_respects_bounds_and_closed_state(self):
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            mock_fb = _make_mock_solver(
                t,
                "mock_fb_slow.py",
                """
data = sys.stdin.read()
time.sleep(0.35)
sys.stdout.write("unsat\\n")
sys.stdout.flush()
""",
            )
            unsafe_reset = "(reset)\n(declare-const x Int)\n(assert (= x 1))\n(check-sat)\n"
            with SolverPool(str(mock_fb), jobs=1, policy="p1-fallback-bound") as pool:
                results = [None] * 6
                threads = []

                def worker(idx):
                    results[idx] = pool.solve_smt2(unsafe_reset, timeout_ms=5000)

                for i in range(6):
                    th = threading.Thread(target=worker, args=(i,))
                    th.start()
                    threads.append(th)
                    time.sleep(0.01)
                for th in threads:
                    th.join()
                self.assertTrue(any(r["verdict"] == "queue_full" for r in results), results)
                self.assertEqual(pool._live_workers, 0)
                self.assertEqual(pool._pending, 0)

            # After shutdown, fallback MUST be rejected with pool_closed.
            after = pool.solve_smt2(unsafe_reset, timeout_ms=5000)
            self.assertEqual(after["status"], "solver_error", after)
            self.assertEqual(after["verdict"], "pool_closed", after)

    def test_p1_shutdown_kills_active_leased_worker_and_fallback(self):
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            pid_file = t / "active_pid"
            mock_hang = _make_mock_solver(
                t,
                "mock_active_hang.py",
                f"""
with open({str(pid_file)!r}, "w", encoding="utf-8") as _pf:
    _pf.write(str(os.getpid()))
    _pf.flush()
for line in sys.stdin:
    s = line.strip()
    if s == "(get-info :version)":
        sys.stdout.write('(:version "5.5.0")\\n')
        sys.stdout.flush()
    elif s.startswith('(echo "END-'):
        time.sleep(20)
    elif s.startswith('(echo "'):
        sys.stdout.write(s[7:-2] + "\\n")
        sys.stdout.flush()
""",
            )
            pool = SolverPool(str(mock_hang), jobs=1, policy="p1-shutdown-active")
            holder = []
            th = threading.Thread(target=lambda: holder.append(pool.solve_smt2(self._simple_smt(), timeout_ms=10000)))
            th.start()
            # Wait until worker is spawned and running.
            deadline = time.monotonic() + 3.0
            while not pid_file.exists() and time.monotonic() < deadline:
                time.sleep(0.02)
            self.assertTrue(pid_file.exists())
            time.sleep(0.15)
            t0 = time.monotonic()
            pool.shutdown(wait_timeout=3.0)
            elapsed = time.monotonic() - t0
            th.join(timeout=3.0)
            self.assertLess(elapsed, 3.0)
            self.assertTrue(_wait_pid_dead(int(pid_file.read_text())))
            self.assertEqual(len(holder), 1)
            self.assertNotEqual(holder[0]["status"], "proved")
            self.assertEqual(pool._live_workers, 0)

            # Fallback active process killed by shutdown too.
            fb_pid_file = t / "fb_pid"
            mock_fb_hang = _make_mock_solver(
                t,
                "mock_fb_hang.py",
                f"""
with open({str(fb_pid_file)!r}, "w", encoding="utf-8") as _pf:
    _pf.write(str(os.getpid()))
    _pf.flush()
sys.stdin.read()
time.sleep(20)
""",
            )
            unsafe_reset = "(reset)\n(check-sat)\n"
            pool2 = SolverPool(str(mock_fb_hang), jobs=1, policy="p1-shutdown-fb")
            holder2 = []
            th2 = threading.Thread(target=lambda: holder2.append(pool2.solve_smt2(unsafe_reset, timeout_ms=10000)))
            th2.start()
            deadline2 = time.monotonic() + 3.0
            while not fb_pid_file.exists() and time.monotonic() < deadline2:
                time.sleep(0.02)
            self.assertTrue(fb_pid_file.exists())
            t1 = time.monotonic()
            pool2.shutdown(wait_timeout=3.0)
            self.assertLess(time.monotonic() - t1, 3.0)
            th2.join(timeout=3.0)
            self.assertTrue(_wait_pid_dead(int(fb_pid_file.read_text())))
            self.assertEqual(len(holder2), 1)
            self.assertNotEqual(holder2[0]["status"], "proved")
            self.assertEqual(pool2._live_workers, 0)

    def test_p1_healthy_worker_not_spuriously_killed_on_completed_io(self):
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            mock = _make_mock_solver(
                t,
                "mock_fast_ok.py",
                """
for line in sys.stdin:
    s = line.strip()
    if s == "(get-info :version)":
        sys.stdout.write('(:version "5.5.0")\\n')
        sys.stdout.flush()
    elif s.startswith('(echo "END-'):
        sys.stdout.write("unsat\\n" + s[7:-2] + "\\n")
        sys.stdout.flush()
    elif s.startswith('(echo "'):
        sys.stdout.write(s[7:-2] + "\\n")
        sys.stdout.flush()
""",
            )
            with SolverPool(str(mock), jobs=1, policy="p1-no-spurious-kill") as pool:
                for _ in range(10):
                    r = pool.solve_smt2(self._simple_smt(), timeout_ms=5000)
                    self.assertEqual((r["status"], r["verdict"]), ("proved", "unsat"), r)
                self.assertEqual(pool.spawned_total, 1)
                self.assertEqual(pool.completed_total, 10)
                self.assertEqual(pool._live_workers, 0)

    def test_r2_jobs1_fallback_evicts_idle_worker_never_exceeds_budget(self):
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            pid_log = t / "pids.txt"
            mock = _make_mock_solver(
                t,
                "mock_evict.py",
                f"""
with open({str(pid_log)!r}, "a", encoding="utf-8") as _pf:
    _pf.write(f"{{os.getpid()}}\\n")
if "-t:" in " ".join(sys.argv):
    sys.stdin.read()
    sys.stdout.write("sat\\n")
    sys.stdout.flush()
    sys.exit(0)
for line in sys.stdin:
    s = line.strip()
    if s == "(get-info :version)":
        sys.stdout.write('(:version "5.5.0")\\n')
        sys.stdout.flush()
    elif s.startswith('(echo "END-'):
        sys.stdout.write("unsat\\n" + s[7:-2] + "\\n")
        sys.stdout.flush()
    elif s.startswith('(echo "'):
        sys.stdout.write(s[7:-2] + "\\n")
        sys.stdout.flush()
""",
            )
            with SolverPool(str(mock), jobs=1, policy="r2-jobs1-evict") as pool:
                r1 = pool.solve_smt2(self._simple_smt(), timeout_ms=5000)
                self.assertEqual((r1["status"], r1["verdict"]), ("proved", "unsat"))
                first_pid = int(pid_log.read_text(encoding="utf-8").splitlines()[0])
                self.assertTrue(_pid_alive(first_pid))
                self.assertEqual(pool.live_process_count(), 1)

                unsafe_reset = "(reset)\n(check-sat)\n"
                r2 = pool.solve_smt2(unsafe_reset, timeout_ms=5000)
                self.assertEqual((r2["mode"], r2["verdict"]), ("oneshot_fallback", "sat"))
                # Idle worker MUST have been evicted & reaped before fallback ran.
                self.assertTrue(_wait_pid_dead(first_pid))
                self.assertEqual(pool.live_process_count(), 0)

    def test_r2_shutdown_waits_for_retiring_worker_reap(self):
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            mock = _make_mock_solver(
                t,
                "mock_retire.py",
                """
for line in sys.stdin:
    s = line.strip()
    if s == "(get-info :version)":
        sys.stdout.write('(:version "5.5.0")\\n')
        sys.stdout.flush()
    elif s.startswith('(echo "END-'):
        sys.stdout.write("unsat\\n" + s[7:-2] + "\\n")
        sys.stdout.flush()
    elif s.startswith('(echo "'):
        sys.stdout.write(s[7:-2] + "\\n")
        sys.stdout.flush()
""",
            )
            pool = SolverPool(str(mock), jobs=1, policy="r2-retire-wait", recycle_obligations=1)
            r1 = pool.solve_smt2(self._simple_smt(), timeout_ms=5000)
            self.assertEqual((r1["status"], r1["verdict"]), ("proved", "unsat"))
            self.assertEqual(pool.recycled_total, 1)
            self.assertEqual(len(pool._retiring_workers), 0)
            self.assertEqual(pool.live_process_count(), 0)

            # Simulate a retiring worker whose kill() is slow; shutdown MUST wait for it.
            class SlowRetire:
                def __init__(self):
                    self.reaped = False
                    self.started = threading.Event()
                    self.gate = threading.Event()
                def kill(self):
                    self.started.set()
                    self.gate.wait(timeout=2.0)
                    self.reaped = True

            fake = SlowRetire()
            with pool._cond:
                pool._retiring_workers.add(fake)
            done = threading.Event()
            def run_shutdown():
                pool.shutdown(wait_timeout=3.0)
                done.set()
            th = threading.Thread(target=run_shutdown)
            th.start()
            time.sleep(0.15)
            # shutdown MUST still be waiting while fake retiring worker is unreaped.
            self.assertFalse(done.is_set())
            with pool._cond:
                pool._retiring_workers.discard(fake)
                pool._cond.notify_all()
            fake.gate.set()
            th.join(timeout=2.0)
            self.assertTrue(done.is_set())
            self.assertEqual(pool.live_process_count(), 0)

    def test_r6_shutdown_drains_concurrent_already_reaped_fallback_transfer(self):
        # Case 1: _retire_unreaped_fallbacks() drops an already-reaped proc immediately.
        # Case 2: a proc transferred into _retiring_fallback_procs while shutdown() waits
        # is drained cleanly in shutdown()'s loop and shutdown() returns True.
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            mock = _make_mock_solver(
                t,
                "mock_r6_fb.py",
                "sys.stdin.read(); sys.stdout.write('unsat\\n'); sys.stdout.flush()\n",
            )
            p1 = subprocess.Popen(
                [str(mock)], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=subprocess.PIPE, start_new_session=(os.name == "posix"),
            )
            p1.stdin.close()
            p1.wait(timeout=3.0)
            pool = SolverPool(str(mock), jobs=1, policy="r6-already-reaped")
            with pool._cond:
                pool._active_slots = 1
                pool._active_fallback_procs.add(p1)
            pool._retire_unreaped_fallbacks([p1])
            self.assertEqual(len(pool._retiring_fallback_procs), 0)
            self.assertEqual(len(pool._active_fallback_procs), 0)
            self.assertEqual(pool.live_process_count(), 0)
            self.assertTrue(pool.shutdown(wait_timeout=1.0))

            p2 = subprocess.Popen(
                [str(mock)], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=subprocess.PIPE, start_new_session=(os.name == "posix"),
            )
            pool2 = SolverPool(str(mock), jobs=1, policy="r6-late-transfer")
            with pool2._cond:
                pool2._active_slots = 1
            def late_transfer():
                time.sleep(0.05)
                p2.stdin.close()
                p2.wait(timeout=3.0)
                with pool2._cond:
                    pool2._retiring_fallback_procs.add(p2)
                    pool2._active_slots = 0
                    pool2._cond.notify_all()
            th = threading.Thread(target=late_transfer)
            th.start()
            self.assertTrue(pool2.shutdown(wait_timeout=3.0))
            th.join(timeout=2.0)
            self.assertEqual(len(pool2._retiring_fallback_procs), 0)
            self.assertEqual(pool2.live_process_count(), 0)

    def test_r5_unreaped_fallback_stays_tracked_and_blocks_shutdown(self):
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            mock_stay = _make_mock_solver(
                t,
                "mock_r5_unreaped_fb.py",
                """
for line in sys.stdin:
    s = line.strip()
    if s == "(get-info :version)":
        sys.stdout.write('(:version "5.5.0")\\n')
        sys.stdout.flush()
    elif s == "(check-sat)":
        sys.stdout.write("unknown\\n")
        sys.stdout.flush()
        time.sleep(20)
        break
""",
            )
            import tools.fv_verify.bmc_solver as bmc_mod
            orig_kill_tree = bmc_mod._kill_process_tree
            pool = SolverPool(str(mock_stay), jobs=1, policy="r5-unreaped-fb")
            pool.persistent_supported = False
            fail_kill = True

            def flaky_kill_tree(proc, deadline=None):
                if fail_kill:
                    return False
                return orig_kill_tree(proc, deadline=deadline)

            bmc_mod._kill_process_tree = flaky_kill_tree
            try:
                with self.assertRaisesRegex(Failure, "unknown"):
                    pool.run_session(lambda s: s.sat(), 5000)
                # Process was NOT confirmed reaped: stays tracked & reserved!
                self.assertEqual(len(pool._retiring_fallback_procs), 1)
                self.assertEqual(pool.live_process_count(), 1)
                with self.assertRaises(TimeoutError):
                    pool.shutdown(wait_timeout=0)
                self.assertEqual(len(pool._retiring_fallback_procs), 1)
                self.assertEqual(pool.live_process_count(), 1)
                # Once reap succeeds, shutdown drains cleanly to zero.
                fail_kill = False
                self.assertTrue(pool.shutdown(wait_timeout=5.0))
                self.assertEqual(len(pool._retiring_fallback_procs), 0)
                self.assertEqual(pool.live_process_count(), 0)
            finally:
                bmc_mod._kill_process_tree = orig_kill_tree

    def test_r5_release_retains_worker_when_kill_returns_false(self):
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            mock = _make_mock_solver(
                t,
                "mock_r5_retire_false.py",
                """
for line in sys.stdin:
    s = line.strip()
    if s == "(get-info :version)":
        sys.stdout.write('(:version "5.5.0")\\n')
        sys.stdout.flush()
    elif s.startswith('(echo "END-'):
        sys.stdout.write("unsat\\n" + s[7:-2] + "\\n")
        sys.stdout.flush()
    elif s.startswith('(echo "'):
        sys.stdout.write(s[7:-2] + "\\n")
        sys.stdout.flush()
""",
            )
            from tools.fv_verify.bmc_solver import _PoolWorker
            orig_kill = _PoolWorker.kill
            pool = SolverPool(str(mock), jobs=1, policy="r5-retire-false", recycle_obligations=1)
            fail_kill = True

            def flaky_kill(self_w, deadline=None):
                if fail_kill:
                    return False
                return orig_kill(self_w, deadline=deadline)

            _PoolWorker.kill = flaky_kill
            try:
                r = pool.solve_smt2(self._simple_smt(), timeout_ms=5000)
                self.assertEqual((r["status"], r["verdict"]), ("proved", "unsat"), r)
                # _release() MUST keep unreaped worker in _retiring_workers!
                self.assertEqual(len(pool._retiring_workers), 1)
                self.assertEqual(pool.live_process_count(), 1)
                with self.assertRaises(TimeoutError):
                    pool.shutdown(wait_timeout=0)
                self.assertEqual(len(pool._retiring_workers), 1)
                self.assertEqual(pool.live_process_count(), 1)
                # Once reap succeeds, shutdown drains cleanly to zero.
                fail_kill = False
                self.assertTrue(pool.shutdown(wait_timeout=5.0))
                self.assertEqual(len(pool._retiring_workers), 0)
                self.assertEqual(pool.live_process_count(), 0)
            finally:
                _PoolWorker.kill = orig_kill

    def test_r4_oneshot_whitespace_stderr_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            mock_ws = _make_mock_solver(
                t,
                "mock_ws_stderr.py",
                """
if "-t:" in " ".join(sys.argv):
    sys.stdin.read()
    sys.stderr.write("   \\n")
    sys.stderr.flush()
    sys.stdout.write("unsat\\n")
    sys.stdout.flush()
    sys.exit(0)
for line in sys.stdin:
    s = line.strip()
    if s == "(get-info :version)":
        sys.stdout.write('(:version "5.5.0")\\n')
        sys.stdout.flush()
    elif s == "(check-sat)":
        sys.stderr.write(" ")
        sys.stderr.flush()
        sys.stdout.write("sat\\n")
        sys.stdout.flush()
    elif s == "(exit)":
        sys.exit(0)
""",
            )
            with SolverPool(str(mock_ws), jobs=1, policy="r4-ws-stderr") as pool:
                pool.persistent_supported = False
                res = pool.solve_smt2(self._simple_smt(), timeout_ms=5000)
                self.assertEqual(res["status"], "solver_error", res)
                self.assertEqual(res["reason"], "stderr_nonempty", res)
                self.assertEqual(res["payload"], "")
                with self.assertRaisesRegex(Failure, "solver_error"):
                    pool.run_session(lambda s: s.sat(), 5000)
                self.assertEqual(pool.live_process_count(), 0)

    def test_r4_oneshot_session_unknown_kills_and_reaps_before_release(self):
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            pid_file = t / "oneshot_pid"
            mock_stay_alive = _make_mock_solver(
                t,
                "mock_stay_alive.py",
                f"""
with open({str(pid_file)!r}, "w", encoding="utf-8") as _pf:
    _pf.write(str(os.getpid()))
    _pf.flush()
for line in sys.stdin:
    s = line.strip()
    if s == "(get-info :version)":
        sys.stdout.write('(:version "5.5.0")\\n')
        sys.stdout.flush()
    elif s == "(check-sat)":
        sys.stdout.write("unknown\\n")
        sys.stdout.flush()
        # Stay alive ignoring stdin closure to prove finally kills & reaps!
        time.sleep(20)
        break
""",
            )
            with SolverPool(str(mock_stay_alive), jobs=1, policy="r4-session-reap") as pool:
                pool.persistent_supported = False
                t0 = time.monotonic()
                with self.assertRaisesRegex(Failure, "unknown"):
                    pool.run_session(lambda s: s.sat(), 5000)
                self.assertLess(time.monotonic() - t0, 3.0)
                pid = int(pid_file.read_text(encoding="utf-8"))
                self.assertTrue(_wait_pid_dead(pid, timeout=1.0), "solver leaked after failed one-shot session")
                self.assertEqual(pool.live_process_count(), 0)
                self.assertEqual(len(pool._active_fallback_procs), 0)

    def test_r4_shutdown_entry_deadline_retains_unreaped_idle_worker(self):
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            mock = _make_mock_solver(
                t,
                "mock_idle_reap.py",
                """
for line in sys.stdin:
    s = line.strip()
    if s == "(get-info :version)":
        sys.stdout.write('(:version "5.5.0")\\n')
        sys.stdout.flush()
    elif s.startswith('(echo "END-'):
        sys.stdout.write("unsat\\n" + s[7:-2] + "\\n")
        sys.stdout.flush()
    elif s.startswith('(echo "'):
        sys.stdout.write(s[7:-2] + "\\n")
        sys.stdout.flush()
""",
            )
            pool = SolverPool(str(mock), jobs=1, policy="r4-entry-deadline")
            r = pool.solve_smt2(self._simple_smt(), timeout_ms=5000)
            self.assertEqual((r["status"], r["verdict"]), ("proved", "unsat"), r)
            self.assertEqual(len(pool._idle), 1)
            from tools.fv_verify.bmc_solver import _PoolWorker
            orig_kill = _PoolWorker.kill

            def slow_kill(self_w, deadline=None):
                if deadline is not None and deadline <= time.monotonic():
                    return False
                return orig_kill(self_w, deadline=deadline)

            _PoolWorker.kill = slow_kill
            try:
                with self.assertRaises(TimeoutError):
                    pool.shutdown(wait_timeout=0)
                # Idle worker whose kill did not complete stays accounted in _retiring_workers.
                self.assertEqual(len(pool._idle), 0)
                self.assertEqual(len(pool._retiring_workers), 1)
                self.assertEqual(pool.live_process_count(), 1)
            finally:
                _PoolWorker.kill = orig_kill
            self.assertTrue(pool.shutdown(wait_timeout=5.0))
            self.assertEqual(pool.live_process_count(), 0)

    def test_r3_retiring_worker_charged_exactly_once_and_no_spurious_eviction(self):
        # Verify atomic active -> retiring transfer never double-counts a process.
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            mock = _make_mock_solver(
                t,
                "mock_retire_once.py",
                """
for line in sys.stdin:
    s = line.strip()
    if s == "(get-info :version)":
        sys.stdout.write('(:version "5.5.0")\\n')
        sys.stdout.flush()
    elif s.startswith('(echo "END-'):
        sys.stdout.write("unsat\\n" + s[7:-2] + "\\n")
        sys.stdout.flush()
    elif s.startswith('(echo "'):
        sys.stdout.write(s[7:-2] + "\\n")
        sys.stdout.flush()
""",
            )
            with SolverPool(str(mock), jobs=1, policy="r3-single-charge", recycle_obligations=1) as pool:
                in_kill = threading.Event()
                release_kill = threading.Event()
                observed_counts = []
                from tools.fv_verify.bmc_solver import _PoolWorker
                orig_kill = _PoolWorker.kill

                def hooked_kill(self_w, deadline=None):
                    observed_counts.append((pool.live_process_count(), pool._live_workers, pool._active_slots, len(pool._retiring_workers)))
                    in_kill.set()
                    if deadline is not None and deadline <= time.monotonic():
                        return False
                    release_kill.wait(timeout=2.0)
                    return orig_kill(self_w, deadline=deadline)

                _PoolWorker.kill = hooked_kill
                try:
                    holder = []
                    th = threading.Thread(target=lambda: holder.append(pool.solve_smt2(self._simple_smt(), timeout_ms=5000)))
                    th.start()
                    self.assertTrue(in_kill.wait(timeout=3.0))
                    # Single OS process retiring MUST be charged exactly once (1, not 2).
                    self.assertEqual(observed_counts[0], (1, 1, 0, 1))
                    # Zero-timeout shutdown during retirement MUST raise TimeoutError (not return silently).
                    with self.assertRaises(TimeoutError):
                        pool.shutdown(wait_timeout=0)
                    release_kill.set()
                    th.join(timeout=3.0)
                finally:
                    _PoolWorker.kill = orig_kill
                self.assertEqual(holder[0]["verdict"], "unsat")
                self.assertEqual(pool.live_process_count(), 0)

    def test_r3_shutdown_timeout_raises_when_retirement_exceeds_deadline(self):
        pool = SolverPool("z3", jobs=1, policy="r3-shutdown-timeout")

        class StuckRetire:
            def kill(self):
                pass

        fake = StuckRetire()
        with pool._cond:
            pool._retiring_workers.add(fake)
        try:
            t0 = time.monotonic()
            with self.assertRaises(TimeoutError):
                pool.shutdown(wait_timeout=0.1)
            self.assertGreaterEqual(time.monotonic() - t0, 0.08)
        finally:
            with pool._cond:
                pool._retiring_workers.discard(fake)
                pool._cond.notify_all()
        self.assertTrue(pool.shutdown(wait_timeout=1.0))

    def test_r3_persistent_unsupported_falls_back_to_bounded_oneshot(self):
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            mock = _make_mock_solver(
                t,
                "mock_oneshot_only.py",
                """
if "-t:" in " ".join(sys.argv):
    sys.stdin.read()
    sys.stdout.write("unsat\\n")
    sys.stdout.flush()
    sys.exit(0)
for line in sys.stdin:
    s = line.strip()
    if s == "(get-info :version)":
        sys.stdout.write('(:version "5.5.0")\\n')
        sys.stdout.flush()
    elif s == "(check-sat)":
        sys.stdout.write("sat\\n")
        sys.stdout.flush()
    elif s == "(exit)":
        sys.exit(0)
""",
            )
            with SolverPool(str(mock), jobs=1, policy="r3-no-persistent") as pool:
                pool.persistent_supported = False
                res = pool.solve_smt2(self._simple_smt(), timeout_ms=5000)
                self.assertEqual(res["mode"], "oneshot_fallback", res)
                self.assertEqual(res["fallback_reason"], "persistent_unsupported", res)
                self.assertEqual((res["status"], res["verdict"]), ("proved", "unsat"), res)
                self.assertEqual(pool.spawned_total, 0)
                self.assertEqual(pool.fallback_total, 1)
                self.assertEqual(pool.live_process_count(), 0)

                ver, sat_val = pool.run_session(lambda s: s.sat(), 5000)
                self.assertEqual(ver, "5.5.0")
                self.assertTrue(sat_val)
                self.assertEqual(pool.spawned_total, 0)
                self.assertEqual(pool.fallback_total, 2)
                self.assertEqual(pool.live_process_count(), 0)

    def test_r2_stderr_lock_prevents_read_to_poison_race(self):
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            mock = _make_mock_solver(
                t,
                "mock_late_stderr.py",
                """
for line in sys.stdin:
    s = line.strip()
    if s == "(get-info :version)":
        sys.stdout.write('(:version "5.5.0")\\n')
        sys.stdout.flush()
    elif s.startswith('(echo "END-'):
        sys.stdout.write("unsat\\n" + s[7:-2] + "\\n")
        sys.stdout.flush()
    elif s.startswith('(echo "ACK-'):
        sys.stderr.write("late-diagnostic\\n")
        sys.stderr.flush()
        sys.stdout.write(s[7:-2] + "\\n")
        sys.stdout.flush()
    elif s.startswith('(echo "'):
        sys.stdout.write(s[7:-2] + "\\n")
        sys.stdout.flush()
""",
            )
            with SolverPool(str(mock), jobs=1, policy="r2-stderr-race") as pool:
                for _ in range(10):
                    r = pool.solve_smt2(self._simple_smt(), timeout_ms=5000)
                    self.assertNotEqual(r["status"], "proved", r)
                    self.assertNotEqual(r["verdict"], "unsat", r)
                self.assertEqual(pool.live_process_count(), 0)


if __name__ == "__main__":
    unittest.main()
