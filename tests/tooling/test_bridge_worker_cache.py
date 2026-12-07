from concurrent.futures import ThreadPoolExecutor
import hashlib
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from threading import Barrier
import unittest


def sha256(path):
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for block in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def check_worker_cache(probe, worker):
    digest = sha256(worker)
    worker_name = f"worker-{digest[:16]}" + (".exe" if os.name == "nt" else "")
    with tempfile.TemporaryDirectory(prefix="bridge worker cache ", dir=Path.cwd()) as directory:
        root = Path(directory)
        temp = root / "temp"
        temp.mkdir()
        env = dict(os.environ, TMPDIR=str(temp), TMP=str(temp), TEMP=str(temp))
        for key in ("KEEL_BRIDGE_WORKER_CACHE_DIR", "KEEL_BRIDGE_WORKER_NO_CACHE",
                    "KEEL_GLOBAL_CACHE_DIR", "KEEL_LLVM_BRIDGE_EXEC_DIR"):
            env.pop(key, None)

        def emit(name, overrides):
            output = root / f"{name}.o"
            subprocess.run([probe, "--emit-worker-object", output], env=env | overrides,
                           check=True, timeout=60)
            assert output.stat().st_size > 0

        def check_worker(cache):
            cached = cache / worker_name
            assert {entry.name for entry in cache.iterdir()} == {worker_name, f"{worker_name}.lock"}
            assert cached.stat().st_size == worker.stat().st_size
            if os.name != "nt":
                assert cached.stat().st_mode & 0o777 == 0o755
            return cached

        cache = root / "direct % cache"
        global_cache = root / "global % cache"
        explicit = dict(KEEL_BRIDGE_WORKER_CACHE_DIR=str(cache), KEEL_GLOBAL_CACHE_DIR=str(global_cache))
        emit("cold", explicit)
        cached = check_worker(cache)
        assert sha256(cached) == digest
        before = cached.stat()
        dir_mtime = cache.stat().st_mtime_ns
        emit("warm", explicit)
        after = cached.stat()
        assert (after.st_dev, after.st_ino, after.st_mtime_ns) == (before.st_dev, before.st_ino, before.st_mtime_ns)
        assert cache.stat().st_mtime_ns == dir_mtime
        assert not global_cache.exists()

        cached.write_bytes(b"truncated worker")
        emit("repair", explicit)
        assert sha256(check_worker(cache)) == digest
        if os.name != "nt":
            cached.chmod(0o644)
            emit("repair-mode", explicit)
            check_worker(cache)

        start = Barrier(4)

        def concurrent_emit(index):
            start.wait(timeout=10)
            emit(f"concurrent-{index}", {"KEEL_GLOBAL_CACHE_DIR": str(global_cache)})

        with ThreadPoolExecutor(max_workers=4) as pool:
            list(pool.map(concurrent_emit, range(4)))
        assert not global_cache.exists()
        default_cache = temp / "keel-llvm-bridge-workers"
        default_worker = check_worker(default_cache)
        assert sha256(default_worker) == digest
        before = default_worker.stat()

        emit("default", {})
        after = check_worker(default_cache).stat()
        assert (after.st_dev, after.st_ino, after.st_mtime_ns) == (before.st_dev, before.st_ino, before.st_mtime_ns)

        bypass = root / "bypass cache"
        emit("bypass", {"KEEL_BRIDGE_WORKER_CACHE_DIR": str(bypass), "KEEL_BRIDGE_WORKER_NO_CACHE": "1"})
        assert not bypass.exists()
        assert list(temp.iterdir()) == [default_cache]


class BridgeWorkerCacheTests(unittest.TestCase):
    artifacts = None

    def test_worker_cache(self):
        artifacts = self.artifacts
        if artifacts is None:
            probe = os.environ.get("KEEL_BRIDGE_TEST_PROBE")
            worker = os.environ.get("KEEL_BRIDGE_TEST_WORKER")
            if not probe or not worker:
                self.skipTest("Set KEEL_BRIDGE_TEST_PROBE and KEEL_BRIDGE_TEST_WORKER to the built executables")
            artifacts = (Path(probe).resolve(), Path(worker).resolve())
        check_worker_cache(*artifacts)


if __name__ == "__main__":
    BridgeWorkerCacheTests.artifacts = tuple(map(Path, sys.argv[1:]))
    unittest.main(argv=sys.argv[:1])
