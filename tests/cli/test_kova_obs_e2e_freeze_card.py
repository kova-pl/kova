"""Exercise the native producer, mmap freeze and public memory card reader."""

import json
import os
from pathlib import Path
import platform
import struct
import subprocess
import tempfile
import unittest
import uuid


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
    if !unsafe { kova_obs_ring_freeze(0x2003, 42, 0) } { return 6 }
    return 0
}
"""


class KovaObsFreezeCard(unittest.TestCase):
    def test_adaptive_arena(self):
        with tempfile.TemporaryDirectory(prefix="kova_obs_") as temp:
            root = Path(temp)
            src, exe = root / "main.kova", root / "kova_obs_fixture"
            src.write_text(KOVA_OBS_FIXTURE, encoding="utf-8")
            env = dict(os.environ, KOVA_DAEMON="0", KOVA_OBS_SYMBOL_INDEX=str(root / "index.json"))
            subprocess.run([KOVA_OBS_BIN, "build", "-O2", src, "-o", exe], env=env, check=True, timeout=240)
            sym = exe.with_suffix(".kova_sym")
            symbols = sym.read_bytes()
            self.assertEqual(symbols[:8], b"KOVSYM01")
            marker = b"kova_obs_memory"
            self.assertIn(marker, subprocess.check_output(["nm", exe], timeout=240))
            subprocess.run(["strip", exe], check=True, timeout=240)
            self.assertNotIn(marker, subprocess.check_output(["nm", exe], timeout=240))
            subprocess.run([exe], check=True, timeout=240,
                           env=dict(env, KOVA_OBS_RING_DIR=temp, KOVA_OBS_RING_SLOTS="4096"))
            ring, = root.glob("kova_obs_*.kobs")
            data = ring.read_bytes()
            self.assertEqual(len(data), 128 + 4096 * 32)
            self.assertEqual(struct.unpack_from("<4sBBH", data), (b"KOBS", 2, 0, 128))
            self.assertEqual(data[8:12], symbols[10:14])
            self.assertEqual(data[24:56], symbols[16:48])
            build_id = data[24:24 + data[11]]
            self.assertTrue(any(build_id))
            macho = platform.system() == "Darwin"
            if macho:
                audit = Path(__file__).resolve().parents[2] / "std/mem/audit.kova"
                line = next(i for i, text in enumerate(audit.read_text().splitlines(), 1)
                            if text.startswith("pub fn kova_obs_memory("))
                self.assertEqual((data[10], data[11]), (2, 16))
                output = subprocess.check_output(["dwarfdump", "--uuid", exe], text=True, timeout=240)
                self.assertEqual(build_id, uuid.UUID(output.split()[1]).bytes)
            self.assertEqual(struct.unpack_from("<Q", data, 64)[0], 5)
            self.assertEqual(struct.unpack_from("<IIQHHI", data, 104), (7, 4096, 0, 32, 1, 1))
            slots = list(struct.iter_unpack("<IHHIIQQ", data[128:288]))
            self.assertEqual([s[1] for s in slots], [0x2002, 0x2001, 0x2003, 0x2004, 2])
            self.assertEqual(slots[-1][3:], (42, 0, 0x2003, 42))
            arena, ledger = divmod(slots[1][5], 1 << 32)
            self.assertTrue(arena and ledger)

            def obs(*args):
                return subprocess.check_output([KOVA_OBS_BIN, "obs", *args], env=env, timeout=240)

            self.assertEqual(obs("verify", ring, "--symbols", sym).strip(), b"verified")
            info = obs("inspect", ring).decode()
            self.assertIn("KOBS v2.0", info)
            self.assertIn("build_id=" + build_id.hex(), info)
            self.assertIn("retained=5 [0,5)", info)
            decoded = obs("decode", ring, "--symbols", sym, "--format", "jsonl")
            events = [json.loads(line) for line in decoded.splitlines()]
            self.assertEqual([e["event"] for e in events], [
                "chunk_pool_miss", "arena_chunk_borrow", "adaptive_shrink", "release_os", "ring_freeze"])
            for i, event in enumerate(events):
                self.assertEqual(event["seq"], i)
                fields = ("event_kind", "flags", "task_id", "loc_id", "arg0", "arg1")
                self.assertEqual(tuple(event[k] for k in fields), slots[i][1:])
            for event in events[:-1]:
                self.assertGreater(event["task_id"], 0)
                self.assertTrue(event["loc_id"] & 0x80000000)
                self.assertEqual(event["status"], "resolved")
                self.assertIn(marker.decode(), event["fn"])
                if macho:
                    self.assertTrue(event["loc"].endswith(f"audit.kova:{line}"), event)
            memory = ["memory", "--capture", f"file:{ring}", "--symbols", f"file:{sym}"]
            for fmt in ("agent", "json"):
                output = obs(*memory, "--format", fmt)
                self.assertLessEqual(len(output), 2048)
                card = json.loads(output)
                self.assertEqual(card["fn"], events[1]["fn"])
                if macho:
                    self.assertEqual(card["loc"], events[1]["loc"])
                print(f"{fmt} card={len(output)} B fn={card['fn']} loc={card.get('loc')}")
                for key, value in dict(v=1, kind="memory_spike", arena=arena, ledger=ledger, lost=0,
                                       pool_misses=1, borrow_count=1, borrow_b=262160, shrink_count=1,
                                       shrink_b=262144, release_b=262160, retained_delta_b=0).items():
                    self.assertEqual(card[key], value, card)

            # Move the same events across the wrap boundary. Earlier slots
            # are empty and two publications fall outside the safe window.
            wrapped = bytearray(data)
            wrapped[128:288] = bytes(160)
            wrapped[-128:] = data[128:256]
            wrapped[128:160] = data[256:288]
            struct.pack_into("<Q", wrapped, 64, 4097)
            struct.pack_into("<Q", wrapped, 112, 2)
            ring.write_bytes(wrapped)
            partial = json.loads(obs(*memory, "--format", "json"))
            self.assertEqual((partial["lost"], partial["coverage"]), (2, "partial"))
            self.assertEqual((partial["borrow_count"], partial["shrink_count"]), (1, 1))
            struct.pack_into("<H", wrapped, 120, 0)
            ring.write_bytes(wrapped)
            result = subprocess.run([KOVA_OBS_BIN, "obs", *memory, "--format", "json"],
                                    env=env, capture_output=True, timeout=240)
            self.assertNotEqual(result.returncode, 0)
