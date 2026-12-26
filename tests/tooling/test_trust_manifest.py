"""Exercise the optional exporter against live inspect identities."""
import json
import os
from pathlib import Path
import subprocess
import sys
import unittest

KOVA = os.environ.get("KOVA_BIN", "kova")
EXPORT = [sys.executable, "-B", "scripts/trust_manifest.py", "--kova", KOVA]


class TrustManifestTest(unittest.TestCase):
    def test_native_paths(self):
        report = json.loads(subprocess.check_output(EXPORT + ["--json"]))
        readable = subprocess.check_output(EXPORT, text=True)
        self.assertEqual(report["schema"], "kova.trust-manifest.v1")
        dma, semaphore = report["apis"]
        self.assertEqual(dma["api"], "std.io.ArenaDmaBuffer.new")
        self.assertEqual(semaphore["api"], "std.sync.Semaphore.new")
        manager, = [p for p in dma["paths"] if p["kind"] == "manager"]
        self.assertEqual(manager["via"], [dma["api"], "std.io.ArenaDmaBuffer.allocate"])
        self.assertEqual((manager["slot"], manager["type"]), ("mem", "ArenaMgr"))
        self.assertIn("Manager mem = ArenaMgr", readable)
        self.assertNotIn("fully verified", readable.lower())
        for api, exports in [
            (dma, {"keel_mem_current", "keel_chunk_mgr_alloc_bytes",
                   "kova_arena_dma_pin", "kova_arena_dma_unpin"}),
            (semaphore, {"keel_sync_sem_create", "keel_sync_sem_destroy"}),
        ]:
            snapshot = json.loads(subprocess.check_output(
                [KOVA, "inspect", "ai-context", api["file"], "--doc-tags", "--format=json"]))
            identities = {s["qualified_name"]: s for s in snapshot["symbols"]}
            self.assertIs(api["fully_verified"], False)
            self.assertEqual(api["status"], "incomplete")
            self.assertEqual(set(api["manual"]), {"keep_alive", "layout", "sync", "release"})
            for text in api["manual"].values():
                self.assertTrue(text)
                self.assertIn(text, readable)
            ffi = [p for p in api["paths"] if p["kind"] == "ffi"]
            self.assertEqual({p["native"]["export"] for p in ffi}, exports)
            self.assertEqual({p["phase"] for p in ffi}, {"construct", "release"})
            for path in ffi:
                self.assertEqual(path["via"][0], api["api"])
                for name in path["via"]:
                    symbol = api["symbols"][name]
                    self.assertEqual(symbol, {k: identities[name][k] for k in symbol})
                external = path["via"][-1]
                native = path["native"]
                self.assertEqual(identities[external]["name"], native["export"])
                line = Path(native["file"]).read_text().splitlines()[native["line"] - 1]
                self.assertIn(native["export"], line)
                self.assertIn(path["native_resource"], readable)
                self.assertEqual(path["external_summary"], "unknown")
                self.assertIn({"symbol": external, "reason": "missing external summary"},
                              api["unknown"])
                self.assertIn(f"unknown {external}", readable)


if __name__ == "__main__":
    unittest.main()
