"""Exercise the native producer, mmap freeze and public memory card reader."""

import json
import os
from pathlib import Path
import struct
import subprocess
import tempfile
import unittest


KOVA_OBS_BIN = Path(os.environ.get("KOVA_BIN", Path(__file__).resolve().parents[2] / "build/kova")).resolve()
KOVA_OBS_FIXTURE = """
import std.bytes.bytesize.{ByteSize}
import std.mem.ledger.{MemLedger}
import std.mem.scope_arena.{ScopeArena}
import std.mem.chunk_pool.{ChunkPool}

extern "C" fn kova_obs_ring_acquire_worker(id: u32) -> usize
extern "C" fn kova_obs_ring_freeze(kind: u32, task: u64, out: usize) -> bool
extern "C" fn kova_obs_ring_shutdown()

fn main() -> i64 {
    ChunkPool.drain_all()
    let ledger = MemLedger.root("chunks", ByteSize.b(1048576)) catch { return 1 }
    let mut arena = ScopeArena.with_ledger("test", ByteSize.b(327680), ledger.retain()) catch { return 2 }
    if unsafe { kova_obs_ring_acquire_worker(7) } == 0 { return 3 }
    defer { unsafe { kova_obs_ring_shutdown() } }
    let block: [16384]u8 = [0; 16384]
    for _ in 0..4 {
        if !arena.alloc_slice_copy[u8](block[..]).is_ok() { return 4 }
    }
    if !arena.alloc_pod[i64](42).is_ok() { return 5 }
    for _ in 0..9 { arena.reset() }
    ChunkPool.drain_all()
    if !unsafe { kova_obs_ring_freeze(33, 0, 0) } { return 6 }
    return 0
}
"""


class KovaObsFreezeCard(unittest.TestCase):
    def test_adaptive_arena(self):
        with tempfile.TemporaryDirectory(prefix="kova_obs_") as temp:
            root = Path(temp)
            src, exe = root / "main.kova", root / "kova_obs_fixture"
            src.write_text(KOVA_OBS_FIXTURE, encoding="utf-8")
            subprocess.run([KOVA_OBS_BIN, "build", "--obs=lite", src, "-o", exe], check=True, timeout=240)
            subprocess.run([exe], check=True, timeout=240,
                           env=dict(os.environ, KOVA_OBS_RING_DIR=temp, KOVA_OBS_RING_SLOTS="4096"))
            ring, = root.glob("kova_obs_*.ring")
            data = ring.read_bytes()
            self.assertEqual(data[:8], b"KOVOBS01")
            self.assertEqual(struct.unpack_from("<Q", data, 96)[0], 4)
            slots = list(struct.iter_unpack("<QQQIHBB", data[128:256]))
            self.assertEqual([s[5] for s in slots], [32, 31, 33, 34])
            arena, ledger = divmod(slots[1][2], 1 << 32)
            self.assertTrue(arena and ledger)
            for fmt in ("agent", "json"):
                cmd = [KOVA_OBS_BIN, "obs", "memory", "--capture", f"file:{ring}", "--format", fmt]
                output = subprocess.check_output(cmd, timeout=240)
                self.assertLessEqual(len(output), 2048)
                card = json.loads(output)
                for key, value in dict(v=1, kind="memory_spike", arena=arena, ledger=ledger, lost=0,
                                       pool_misses=1, borrow_count=1, borrow_b=262160, shrink_count=1,
                                       shrink_b=262144, release_b=262160, retained_delta_b=0).items():
                    self.assertEqual(card[key], value, card)

            # Move the same events across the wrap boundary. Earlier slots
            # are empty and two publications fall outside the safe window.
            wrapped = bytearray(data)
            wrapped[128:256] = bytes(128)
            wrapped[-96:] = data[128:224]
            wrapped[128:160] = data[224:256]
            struct.pack_into("<Q", wrapped, 64, 4097)
            struct.pack_into("<Q", wrapped, 96, 4097)
            ring.write_bytes(wrapped)
            partial = json.loads(subprocess.check_output(cmd, timeout=240))
            self.assertEqual((partial["lost"], partial["coverage"]), (2, "partial"))
            self.assertEqual((partial["borrow_count"], partial["shrink_count"]), (1, 1))
            struct.pack_into("<I", wrapped, 80, 0)
            ring.write_bytes(wrapped)
            result = subprocess.run(cmd, capture_output=True, timeout=240)
            self.assertNotEqual(result.returncode, 0)
