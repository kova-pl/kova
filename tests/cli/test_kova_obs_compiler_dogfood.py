"""Offline compiler/UI cards from independent v2 wire fixtures and a native build."""

import json
import os
from pathlib import Path
import struct
import subprocess
import tempfile
import unittest


KOVA_BIN = Path(os.environ.get("KOVA_BIN", Path(__file__).resolve().parents[2] / "build/kova"))
KOVA_ID = bytes(range(16))
KOVA_PRESSURE = [(kind, 0, 0, 0, 0) for kind in (0x2001, 0x2002, 0x2003, 0x2006)]


def kova_recording(records):
    capacity = 64
    data = bytearray(128 + capacity * 32)
    struct.pack_into("<4sHHHBBI", data, 0, b"KOBS", 2, 128, 1, 2, 16, 2)
    data[24:40] = KOVA_ID
    struct.pack_into("<QQ", data, 56, 10**9, len(records))
    struct.pack_into("<IIQHHI", data, 104, 7, capacity, 0, 32, 1, 1)
    for i, (kind, flags, site, a, b) in enumerate(records):
        struct.pack_into("<IHHIIQQ", data, 128 + i * 32, i * 1000, kind, flags, 0, site, a, b)
    return data


def kova_symbols():
    name, path = b"render_frame", b"/home/private/app.kova"
    header = struct.pack("<8sHHBBH32s5I12x", b"KOVSYM01", 1, 1, 2, 16, 0, KOVA_ID,
                         2, 0, 1, 1, len(name + path))
    locations = b"".join(struct.pack("<5I", 0, 0, line, 7, 0) for line in (10, 42))
    return header + locations + struct.pack("<4I", 0, len(name), len(name), len(path)) + name + path


class KovaObsCompilerDogfood(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="kova_obs_")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.env = dict(os.environ, KOVA_DAEMON="0", KOVA_OBS_SYMBOL_INDEX=str(self.root / "index.json"))
        self.capture = self.root / "trace.kobs"
        self.symbols = self.root / "trace.kova_sym"
        self.symbols.write_bytes(kova_symbols())

    def kova(self, *args):
        result = subprocess.run([KOVA_BIN, *args], env=self.env, capture_output=True, timeout=240)
        self.assertEqual(result.returncode, 0, result.stderr[-2000:])
        return result.stdout

    def check_profile(self, records, selector, expected):
        self.capture.write_bytes(kova_recording(records + KOVA_PRESSURE))
        for command in ("decode", "inspect"):
            for card in ("auto", selector):
                for fmt in ("agent", "json"):
                    with self.subTest(command=command, card=card, fmt=fmt):
                        out = self.kova("obs", command, self.capture, "--symbols", self.symbols,
                                        "--card=" + card, "--format=" + fmt)
                        self.assertLess(len(out), 2048)
                        self.assertNotIn(b"/home/", out)
                        data = json.loads(out)
                        fields = dict(expected, v=1, site=2, loc="app.kova:42:7", fn="render_frame",
                                      arena_borrows=1, pool_misses=1, arena_shrinks=1,
                                      bloat_retires=1, truncated=False)
                        self.assertEqual({k: data[k] for k in fields}, fields)

    def test_compile(self):
        records = [(0x7002, 1, 1, 2, 1000), (0x6001, 0, 1, 1, 2)]
        records += [(0x6002, 0, 1, i, 1000 * i) for i in range(1, 8)]
        records += [(0x6002, 0, 1, 3, 5_000_000_000), (0x6003, 0, 1, 7, 3), (0x6003, 0, 1, 1, 1)]
        records += [(0x6004, 0, 2 if i == 9 else 1, i, i * 1_000_000) for i in (7, 9, 6, 8)]
        self.check_profile(records, "compile", dict(
            kind="compile_profile", scan_us=1, parse_us=2, hir_us=5_000_003, mono_us=4,
            codegen_us=5, link_us=6, daemon_us=7, cache_hits=8, cache_misses=4,
            slow_units=[{"id": i, "us": i * 1000} for i in (9, 8, 7)]))

    def test_ui(self):
        records = [(0x7001, 0, 1, 1, 16_000_000), (0x7002, 2, 1, 1, 12_000_000),
                   (0x7002, 3, 2, 2, 24_000_000), (0x7002, 0, 1, 3, 10_000_000),
                   (0x7003, 0, 1, 9, 3), (0x7003, 0, 1, 5, 4), (0x7004, 0, 1, 2, 1),
                   (0x7005, 0, 1, 1, 10), (0x7006, 0, 1, 1, 9001)]
        self.check_profile(records, "ui", dict(
            kind="ui_frame_health", frames=3, jank_frames=1, p50_frame_us=12000,
            p99_frame_us=24000, max_frame_us=24000, reactive_flushes=2, max_dirty_nodes=9,
            max_cascade_depth=4, scroll_fallbacks=1, cache_pressure_events=1,
            fast_refreshes=1, max_refresh_us=9))

    def test_fallback(self):
        for kind, selector, expected in [(0x4001, "incident", "incident"), (0x2001, "memory", "memory_spike"),
                                         (0x1002, "diff", "diff_latency")]:
            self.capture.write_bytes(kova_recording([(kind, 0, 1, 1000, 0)]))
            for card in ("auto", selector):
                out = self.kova("obs", "decode", self.capture, "--card=" + card, "--format=json")
                self.assertEqual(json.loads(out)["kind"], expected)

    def test_live_compiler_profile(self):
        symbols = KOVA_BIN.with_suffix(".kova_sym")
        self.assertGreater(symbols.stat().st_size, 0)
        source = Path(__file__).resolve().parents[1] / "serde/api_test.kova"
        self.env.update(KOVA_LOCAL_CACHE_DIR=str(self.root / "local"),
                        KOVA_OBS_DUMP_ON_EXIT=str(self.capture))
        self.kova("build", source, "-o", self.root / "serde", "--global-cache-dir", self.root / "cache")
        del self.env["KOVA_OBS_DUMP_ON_EXIT"]
        out = self.kova("obs", "decode", self.capture, "--symbols", symbols,
                        "--card=compile", "--format=agent")
        self.assertLess(len(out), 2048)
        profile = json.loads(out)
        self.assertEqual(profile["kind"], "compile_profile")
        self.assertFalse(profile["truncated"])
        for phase in ("scan_us", "hir_us", "link_us"):
            self.assertGreater(profile[phase], 0)
        self.assertGreater(profile["cache_hits"] + profile["cache_misses"], 0)
        self.assertIn("kova_query_build.kova", profile["loc"])

    def test_build(self):
        source, exe = self.root / "main.kova", self.root / "app"
        source.write_text('fn main() -> i64 { println("kova build ok"); return 0 }\n')
        self.env.update(KOVA_OBS_RING_DIR=str(self.root), KOVA_NO_CACHE="1")
        self.kova("build", source, "-o", exe)
        self.assertEqual(subprocess.check_output([exe], timeout=240), b"kova build ok\n")
        ring, = self.root.glob("kova_obs_*.kobs")
        raw = self.kova("obs", "decode", ring, "--symbols=off", "--format=jsonl")
        events = [json.loads(line) for line in raw.splitlines()]
        anchors = [e for e in events if 0x6001 <= e["event_kind"] <= 0x6004]
        self.assertLess(len(anchors), 30)
        for kind in (0x6001, 0x6002):
            phases = [e for e in anchors if e["event_kind"] == kind]
            self.assertEqual([e["arg0"] for e in phases], [1, 3, 6])
            self.assertTrue(all(e["arg1"] > 0 for e in phases))
        self.assertEqual(sum(e["event_kind"] == 0x6003 for e in anchors), 1)
        profile = json.loads(self.kova("obs", "decode", ring, "--symbols=off", "--card=auto", "--format=json"))
        self.assertEqual(profile["kind"], "compile_profile")
        self.assertGreater(profile["hir_us"], 0)

    def test_daemon_request(self):
        self.env.update(KOVA_OBS_RING_DIR=str(self.root), KOVA_DAEMON_SOCK=str(self.root / "daemon.sock"))
        try:
            self.kova("daemon", "start")
            self.kova("daemon", "status", "--json")
        finally:
            self.kova("daemon", "stop")
        ring, = self.root.glob("kova_obs_*.kobs")
        raw = self.kova("obs", "decode", ring, "--symbols=off", "--format=jsonl")
        events = [json.loads(line) for line in raw.splitlines()]
        pairs = [e["event_kind"] for e in events if e["arg0"] == 7 and e["event_kind"] in (0x6001, 0x6002)]
        self.assertTrue(pairs)
        self.assertEqual(pairs, [0x6001, 0x6002] * (len(pairs) // 2))
