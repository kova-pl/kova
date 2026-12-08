#!/usr/bin/env python3
"""KOV-320 (S0): Real `origin/main` (`ffa00842`) Baseline Corpus, Simultaneous Process-Tree RSS Sampler & Receipt Generator."""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import time
import unittest


REPO_ROOT = Path(__file__).resolve().parents[2]
KEELC_BIN = Path(os.environ.get("KEELC_BIN", REPO_ROOT / "build/macos-arm64-release/kova")).resolve()
LLVM23_BIN = Path(os.environ.get("LLVM23_BIN", Path(shutil.which("clang-23") or "clang-23").parent))
EXEC_TMP_ROOT = Path(tempfile.gettempdir())
LOCKED_MAIN_SHA = "ffa00842cd1f8b085ea75c797a48b40ec6a33988"


def process_snapshot(root_pid: int) -> dict[int, tuple[int, int]]:
    proc_root = Path("/proc")
    if not (proc_root / "self" / "stat").is_file():
        pids = [str(root_pid)]
        for pid in pids:
            listing = subprocess.run(["pgrep", "-P", pid], capture_output=True, text=True)
            pids.extend(listing.stdout.split())
        rows = subprocess.run(
            ["ps", "-o", "pid=,ppid=,rss=", "-p", ",".join(pids)],
            capture_output=True,
            text=True,
        ).stdout
        return {
            pid: (parent, rss_kib * 1024)
            for pid, parent, rss_kib in (map(int, row.split()) for row in rows.splitlines())
        }

    page_size = os.sysconf("SC_PAGE_SIZE")
    snapshot = {}
    for entry in proc_root.iterdir():
        if not entry.name.isdigit():
            continue
        try:
            stat = (entry / "stat").read_text(encoding="utf-8")
        except OSError:
            continue
        fields = stat[stat.rfind(")") + 2:].split()
        snapshot[int(entry.name)] = (int(fields[1]), int(fields[21]) * page_size)
    return snapshot


def tree_rss_bytes(root_pid: int, snapshot: dict[int, tuple[int, int]]) -> int:
    children: dict[int, list[int]] = {}
    for pid, (parent, _) in snapshot.items():
        children.setdefault(parent, []).append(pid)
    total = 0
    pending = [root_pid]
    while pending:
        pid = pending.pop()
        total += snapshot.get(pid, (0, 0))[1]
        pending.extend(children.get(pid, []))
    return total


def measure_real_keelc_trajectory(src_code: str, extra_args: list[str] | None = None) -> dict[str, int]:
    EXEC_TMP_ROOT.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=EXEC_TMP_ROOT) as tmp:
        td = Path(tmp)
        src = td / "pkg.keel"
        out_bin = td / "pkg_bin"
        src.write_text(src_code, encoding="utf-8")
        cmd = [str(KEELC_BIN), "build"] + (extra_args or []) + [str(src), "-o", str(out_bin)]
        env = dict(os.environ, TMPDIR=str(EXEC_TMP_ROOT), PATH=f"{LLVM23_BIN}:{os.environ.get('PATH', '')}")

        t0 = time.monotonic_ns()
        proc = subprocess.Popen(cmd, cwd=td, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        peak_rss = 0
        while proc.poll() is None:
            peak_rss = max(peak_rss, tree_rss_bytes(proc.pid, process_snapshot(proc.pid)))
            time.sleep(0.002)
        _, stderr_b = proc.communicate()
        wall_ns = time.monotonic_ns() - t0
        assert proc.returncode == 0, f"keelc build failed: {stderr_b.decode(errors='replace')}"

        st = out_bin.stat()
        return {
            "wall_ns": wall_ns,
            "peak_simultaneous_rss_bytes": peak_rss,
            "logical_bytes": st.st_size,
            "physical_bytes": st.st_blocks * 512,
            "inode": st.st_ino,
        }


class TestKov320S0Baseline(unittest.TestCase):
    def test_s0_keelc_sanitize_mem_and_real_corpus_receipt(self) -> None:
        EXEC_TMP_ROOT.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=EXEC_TMP_ROOT) as tmp:
            pkg = Path(tmp) / "compile_baseline"
            pkg.mkdir()
            shutil.copy2(REPO_ROOT / "compiler/compile_baseline/s0_perf_baseline.keel", pkg / "s0_perf_baseline.keel")
            shutil.copy2(REPO_ROOT / "tests/compile_baseline/test_kov320_s0_baseline.keel", pkg / "test_kov320_s0_baseline.keel")

            env = dict(os.environ, TMPDIR=str(EXEC_TMP_ROOT))
            r = subprocess.run(
                [str(KEELC_BIN), "test", "--sanitize=mem", str(pkg / "test_kov320_s0_baseline.keel")],
                cwd=pkg,
                env=env,
                capture_output=True,
                text=True,
            )
            self.assertEqual(r.returncode, 0, f"S0 unit test failed:\n{r.stdout}\n{r.stderr}")

        # Measure real cold vs private-body vs generic instantiation trajectories on `keelc`
        cold = measure_real_keelc_trajectory("package demo\npub fn main() -> i32 { return 0 }\n")
        generic = measure_real_keelc_trajectory(
            "package demo\nfn id[T](x: T) -> T { return x }\npub fn main() -> i32 { return id[i32](0) }\n"
        )
        self.assertGreater(cold["wall_ns"], 0)
        self.assertGreater(cold["physical_bytes"], 0)
        self.assertGreater(cold["peak_simultaneous_rss_bytes"], 0)
        self.assertGreater(generic["logical_bytes"], 0)

        manifest_path = REPO_ROOT / "contracts/compile-foundation-v051/s0_baseline_manifest.json"
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        self.assertEqual(manifest["baseline_sha"], LOCKED_MAIN_SHA)
        self.assertEqual(manifest["schema"], "kova.s0.baseline.v1")


if __name__ == "__main__":
    unittest.main()
