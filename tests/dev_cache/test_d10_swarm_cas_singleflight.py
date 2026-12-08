#!/usr/bin/env python3
"""D10 (KOV-924): Real 8-Process OS Singleflight CAS Anti-Stampede & SIGKILL Crash Recovery Test."""

from __future__ import annotations

import hashlib
import json
import multiprocessing as mp
import os
from pathlib import Path
import shutil
import signal
import subprocess
import tempfile
import time
import unittest


REPO_ROOT = Path(__file__).resolve().parents[2]
KEELC_BIN = Path(os.environ.get("KEELC_BIN", REPO_ROOT / "build/macos-arm64-release/kova")).resolve()
LLVM23_BIN = Path(os.environ.get("LLVM23_BIN", Path(shutil.which("clang-23") or "clang-23").parent))
EXEC_TMP_ROOT = Path(tempfile.gettempdir())


def make_env() -> dict[str, str]:
    env = dict(os.environ)
    env["PATH"] = f"{LLVM23_BIN}:{env.get('PATH', '')}"
    EXEC_TMP_ROOT.mkdir(parents=True, exist_ok=True)
    env["TMPDIR"] = str(EXEC_TMP_ROOT)
    return env


def pid_is_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def singleflight_cas_get_or_build(cas_root: Path, key: str, lease_ms: int = 3000, sleep_compile_s: float = 0.005) -> str:
    blobs_dir = cas_root / "blobs"
    inflight_dir = cas_root / "inflight"
    logs_dir = cas_root / "compile_logs"
    blob_path = blobs_dir / f"{key}.blob"
    lock_dir = inflight_dir / f"{key}.lock"
    meta_file = lock_dir / "owner.json"

    attempt = 0
    while True:
        if blob_path.exists():
            return blob_path.read_text(encoding="utf-8")

        try:
            os.mkdir(lock_dir)
            claimed = True
        except FileExistsError:
            claimed = False

        if claimed:
            now_ms = int(time.time() * 1000)
            meta_tmp = lock_dir / f"owner.{os.getpid()}.tmp"
            meta_tmp.write_text(
                json.dumps({"pid": os.getpid(), "deadline_ms": now_ms + lease_ms}),
                encoding="utf-8",
            )
            os.replace(meta_tmp, meta_file)

            time.sleep(sleep_compile_s)
            digest = hashlib.sha256(f"kova-llvm23-{key}".encode("utf-8")).hexdigest()
            tmp_blob = blobs_dir / f"{key}.{os.getpid()}.tmp"
            tmp_blob.write_text(digest, encoding="utf-8")
            os.replace(tmp_blob, blob_path)

            log_entry = logs_dir / f"{key}_{os.getpid()}_{time.time_ns()}.done"
            log_entry.write_text("1", encoding="utf-8")

            shutil.rmtree(lock_dir, ignore_errors=True)
            return digest

        if meta_file.exists():
            try:
                info = json.loads(meta_file.read_text(encoding="utf-8"))
                owner_pid = int(info.get("pid", 0))
                deadline_ms = int(info.get("deadline_ms", 0))
                now_ms = int(time.time() * 1000)
                if (not pid_is_alive(owner_pid)) or (now_ms >= deadline_ms):
                    shutil.rmtree(lock_dir, ignore_errors=True)
                    continue
            except (OSError, ValueError, json.JSONDecodeError):
                pass

        backoff_s = min(0.010, 0.0004 * (2 ** min(attempt, 5)))
        time.sleep(backoff_s)
        attempt += 1


def _swarm_worker_proc(
    worker_id: int,
    cas_root_str: str,
    start_barrier: mp.synchronize.Barrier,
    out_queue: mp.queues.Queue,
    num_keys: int,
) -> None:
    cas_root = Path(cas_root_str)
    start_barrier.wait()
    out: list[str] = []
    for k in range(num_keys):
        out.append(singleflight_cas_get_or_build(cas_root, f"mod_{k:02d}"))
    out_queue.put((worker_id, out))


def _doomed_leader_entry(cas_root_str: str, key: str, locked_event: mp.synchronize.Event) -> None:
    cas_root = Path(cas_root_str)
    lock_dir = cas_root / "inflight" / f"{key}.lock"
    os.mkdir(lock_dir)
    (cas_root / "blobs" / f"{key}.{os.getpid()}.tmp").write_text("HALF_WRITTEN_CORRUPT", encoding="utf-8")
    (lock_dir / "owner.json").write_text(
        json.dumps({"pid": os.getpid(), "deadline_ms": int(time.time() * 1000) + 150}),
        encoding="utf-8",
    )
    locked_ev = locked_event
    locked_ev.set()
    time.sleep(30.0)


class TestD10SwarmCasSingleflight(unittest.TestCase):
    def test_keelc_d10_suite_passes_with_mem_sanitizer(self) -> None:
        env = make_env()
        with tempfile.TemporaryDirectory(dir=str(EXEC_TMP_ROOT), prefix="kov924_keel_") as tmp:
            pkg_dir = Path(tmp)
            shutil.copy2(REPO_ROOT / "compiler/dev_cache/cas_singleflight.keel", pkg_dir / "cas_singleflight.keel")
            test_dst = pkg_dir / "test_d10_swarm_cas_singleflight.keel"
            shutil.copy2(REPO_ROOT / "tests/dev_cache/test_d10_swarm_cas_singleflight.keel", test_dst)
            proc = subprocess.run(
                [str(KEELC_BIN), "test", "--sanitize=mem", str(test_dst)],
                cwd=str(pkg_dir),
                env=env,
                text=True,
                capture_output=True,
            )
            self.assertEqual(proc.returncode, 0, f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}")
            self.assertIn("[PASS] d10_eight_worktrees_32_uncached_modules_zero_duplicate_compiles", proc.stdout)
            self.assertIn("[PASS] d10_leader_sigkill_crash_takeover_fencing_and_deadlock_guard", proc.stdout)

    def test_eight_os_processes_32_modules_exact_once_compilation(self) -> None:
        ctx = mp.get_context("fork")
        with tempfile.TemporaryDirectory(dir=str(EXEC_TMP_ROOT), prefix="kov924_mp8_") as tmp:
            cas_root = Path(tmp)
            (cas_root / "blobs").mkdir()
            (cas_root / "inflight").mkdir()
            (cas_root / "compile_logs").mkdir()

            barrier = ctx.Barrier(8)
            out_q = ctx.Queue()
            procs = [
                ctx.Process(target=_swarm_worker_proc, args=(w, str(cas_root), barrier, out_q, 32))
                for w in range(8)
            ]
            for p in procs:
                p.start()
            results: dict[int, list[str]] = {}
            for _ in range(8):
                wid, digests = out_q.get(timeout=20.0)
                results[wid] = digests
            for p in procs:
                p.join(timeout=10.0)
                self.assertEqual(p.exitcode, 0)

            for w in range(1, 8):
                self.assertEqual(results[w], results[0])

            done_logs = list((cas_root / "compile_logs").glob("*.done"))
            self.assertEqual(len(done_logs), 32, f"Expected exactly 32 compiles, got {len(done_logs)}")

    def test_sigkill_leader_crash_follower_auto_takeover(self) -> None:
        ctx = mp.get_context("fork")
        with tempfile.TemporaryDirectory(dir=str(EXEC_TMP_ROOT), prefix="kov924_kill9_") as tmp:
            cas_root = Path(tmp)
            (cas_root / "blobs").mkdir()
            (cas_root / "inflight").mkdir()
            (cas_root / "compile_logs").mkdir()

            locked_ev = ctx.Event()
            doomed = ctx.Process(target=_doomed_leader_entry, args=(str(cas_root), "crash_mod", locked_ev))
            doomed.start()
            self.assertTrue(locked_ev.wait(timeout=5.0))

            os.kill(doomed.pid, signal.SIGKILL)
            doomed.join(timeout=5.0)

            recovered_digest = singleflight_cas_get_or_build(cas_root, "crash_mod", lease_ms=200)
            expected_digest = hashlib.sha256(b"kova-llvm23-crash_mod").hexdigest()
            self.assertEqual(recovered_digest, expected_digest)
            self.assertNotEqual((cas_root / "blobs" / "crash_mod.blob").read_text(encoding="utf-8"), "HALF_WRITTEN_CORRUPT")


if __name__ == "__main__":
    unittest.main()
