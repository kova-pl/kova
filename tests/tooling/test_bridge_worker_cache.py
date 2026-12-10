from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from threading import Barrier
import unittest


class BridgeWorkerCacheTests(unittest.TestCase):
    artifacts = None

    def test_self_exec_without_worker_cache(self):
        artifacts = self.artifacts
        if artifacts is None:
            probe = os.environ.get("KEEL_BRIDGE_TEST_PROBE")
            kova = os.environ.get("KEEL_BRIDGE_TEST_KOVA")
            if not probe or not kova:
                self.skipTest("Set KEEL_BRIDGE_TEST_PROBE and KEEL_BRIDGE_TEST_KOVA")
            artifacts = (Path(probe), Path(kova))
        probe, kova = (path.resolve(strict=True) for path in artifacts)

        with tempfile.TemporaryDirectory(prefix="bridge worker % ") as directory:
            root = Path(directory).resolve()
            temp = root / "temp café"
            temp.mkdir()
            cache = root / "legacy worker cache"
            cache.mkdir()
            old_worker = cache / "worker-old.exe"
            old_worker.write_bytes(b"old worker image")
            global_cache = root / "global cache"
            env = dict(os.environ, TMPDIR=str(temp), TMP=str(temp), TEMP=str(temp),
                       KEEL_SOURCE_ROOT=str(Path(__file__).resolve().parents[2]),
                       KEEL_BRIDGE_WORKER_CACHE_DIR=str(cache),
                       KEEL_GLOBAL_CACHE_DIR=str(global_cache), KEEL_NO_CACHE="1")
            for key in ("KOVA_LLVM_BRIDGE_WORKER_EXE", "KEEL_BRIDGE_WORKER_NO_CACHE"):
                env.pop(key, None)

            start = Barrier(4)

            def emit(index):
                start.wait(timeout=10)
                output = root / f"concurrent-{index}.o"
                subprocess.run([probe, "--emit-worker-object", output.name], cwd=root, env=env,
                               check=True, timeout=60)
                self.assertGreater(output.stat().st_size, 0)

            # Windows C main receives narrow argv. The native probe writes to
            # paths relative to cwd, while the worker transport uses Unicode TMP.
            with ThreadPoolExecutor(max_workers=4) as pool:
                list(pool.map(emit, range(4)))
            self.assertFalse(global_cache.exists())

            request = temp / "missing request"
            worker = subprocess.run([kova, "__internal_llvm_worker", request], env=env,
                                    capture_output=True, timeout=60)
            self.assertEqual(worker.returncode, 69, worker.stderr)
            self.assertIn(b"cannot read LLVM worker request", worker.stderr)

            source = root / "main.kova"
            source.write_text("fn main() -> i64 { return 42 }\n", encoding="utf-8")
            output = root / ("hello.exe" if os.name == "nt" else "hello")
            subprocess.run([kova, "build", source.name, "--release", "-o", output.name],
                           cwd=root, env=env, check=True, timeout=60)
            self.assertEqual(subprocess.run([output], env=env, timeout=60).returncode, 42)
            self.assertEqual(list(cache.iterdir()), [old_worker])
            self.assertEqual(old_worker.read_bytes(), b"old worker image")
            self.assertEqual(list(temp.iterdir()), [])


if __name__ == "__main__":
    BridgeWorkerCacheTests.artifacts = tuple(map(Path, sys.argv[1:]))
    unittest.main(argv=sys.argv[:1])
