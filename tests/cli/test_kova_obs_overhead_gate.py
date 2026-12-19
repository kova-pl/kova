"""Native recorder link and inactive overhead regression gate."""

import os
from pathlib import Path
import re
from statistics import median
import subprocess
import tempfile
import unittest


KOVA_OBS_BIN = Path(os.environ.get("KOVA_BIN", Path(__file__).resolve().parents[2] / "build/kova"))
KOVA_OBS_BIND = """
extern "C" fn kova_exec_bind_worker(id: u32) -> bool
extern "C" fn kova_obs_ring_shutdown()
"""
KOVA_OBS_SETUP = """
    if !unsafe { kova_exec_bind_worker(1) } { return 2 }
    defer { unsafe { kova_obs_ring_shutdown() } }
"""
KOVA_OBS_WORKLOAD = """
import std.mem.{ByteSize}
import std.mem.scope_arena.{ArenaErr, ScopeArena}
import std.task.{monotonic_now_ns}

fn workload() -> Result[i64, ArenaErr] {
    let mut arena = ScopeArena.with_bounds("requests", ByteSize.b(4096), ByteSize.b(1048576))?
    let block: [1024]u8 = [7; 1024]
    let mut sum: i64 = 17
    for i in 0..20000 {
        // Periodic spikes force chunk growth after adaptive shrink.
        let blocks: i64 = if i % 64 == 0 { 128 } else { 4 }
        for _ in 0..blocks { let _ = arena.alloc_slice_copy[u8](block[..])? }
        sum += arena.bytes_used()
        for _ in 0..1024 { sum = (sum * 48271 + 1) % 2147483647 }
        arena.reset()
    }
    return Ok(sum)
}

// declarations
fn main() -> i64 {
    // setup
    let start = monotonic_now_ns()
    let checksum = workload() catch { return 1 }
    let elapsed = monotonic_now_ns() - start
    println(f"{checksum} {elapsed}")
    return 0
}
"""


class KovaObsOverheadGate(unittest.TestCase):
    def test_inactive_overhead(self):
        with tempfile.TemporaryDirectory(prefix="kova_obs_gate_") as tmp:
            work = Path(tmp)
            src = work / "main.kova"
            for mode in ("off", "lite", "train"):
                # Bind before timing so lite exercises real producer callbacks.
                source = KOVA_OBS_WORKLOAD
                if mode != "off":
                    source = source.replace("// declarations", KOVA_OBS_BIND).replace("// setup", KOVA_OBS_SETUP)
                src.write_text(source, encoding="utf-8")
                exe = work / mode
                result = subprocess.run(
                    [KOVA_OBS_BIN, "build", "-O2", f"--obs={mode}", "--global-cache-dir",
                     work / "cache", src, "-o", exe],
                    env=dict(os.environ, KOVA_LOCAL_CACHE_DIR=str(work / "local")),
                    capture_output=True, text=True, timeout=240,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                nm = subprocess.check_output(["nm", exe], text=True, timeout=240)
                names = re.findall(r"\s_?(kova_(?:obs|exec)_\S+)$", nm, re.MULTILINE)
                if mode == "off":
                    with self.subTest(mode=mode, check="strip"):
                        self.assertEqual(names, [])
                else:
                    for name in ("kova_exec_bind_worker", "kova_obs_probe_install",
                                 "kova_obs_probe_try_capture", "kova_obs_safepoint_slow_path"):
                        self.assertIn(name, names)

            samples = {"off": [], "lite": []}
            checksums = set()
            for turn in range(34):
                for mode in (("off", "lite") if turn % 2 else ("lite", "off")):
                    output = subprocess.check_output(
                        [work / mode], text=True, timeout=240,
                        env=dict(os.environ, KOVA_OBS_RING_DIR=tmp, KOVA_OBS_RING_SLOTS="4096"),
                    )
                    checksum, elapsed = map(int, output.split())
                    checksums.add(checksum)
                    self.assertGreater(elapsed, 0)
                    if turn >= 4:
                        samples[mode].append(elapsed)
            self.assertEqual(len(checksums), 1)
            off, lite = (median(samples[mode]) for mode in ("off", "lite"))
            delta = 100 * (lite / off - 1)
            print(f"30 rounds -O2 off={off} ns lite={lite} ns delta={delta:+.5f}%")
            self.assertLess(delta, 0.5)
