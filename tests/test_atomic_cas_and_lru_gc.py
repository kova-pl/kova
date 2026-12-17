#!/usr/bin/env python3
"""Stress the Stage-1 CAS and verify filesystem-level materialization and GC."""

import ctypes
from concurrent.futures import ThreadPoolExecutor
import errno
import json
import os
from pathlib import Path
import random
import signal
import stat
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest

from stage_stage1_test_harness import ROOT, main as stage_harness

sys.path.insert(0, str(ROOT / "tests/migrated_l3"))
from compiler_sidecar import stage_distribution_compiler, stage_shared_bridge


def stage(compiler, directory, env):
    sources = directory / "sources"
    fixture = ROOT / "tests/stage1_conformance/host_artifact_cache_test.kova"
    original = sys.argv
    try:
        sys.argv = [str(ROOT / "tests/stage_stage1_test_harness.py"), str(sources), str(fixture)]
        stage_harness()
    finally:
        sys.argv = original
    harness = directory / ("cache-harness.exe" if os.name == "nt" else "cache-harness")
    staged = {**env, "KEEL_INSTALLED_ROOT": str(sources), "KEEL_STD_DIR": str(sources / "std"),
              "KOVA_STD_DIR": str(sources / "std"), "KEEL_CGU_CACHE": "0"}
    staged.update(dict.fromkeys(("KOVA_CACHE_DIR", "KEEL_CACHE_DIR", "KEEL_GLOBAL_CACHE_DIR"),
                                str(directory / "compiler-cache")))
    executable = stage_distribution_compiler(compiler, sources)
    subprocess.run([executable, "build", sources / "compiler" / fixture.name, "--self-link",
                    "--opt=0", "-o", harness], env=staged, check=True, timeout=480)
    stage_shared_bridge(compiler, harness)
    return harness


def set_mtime(path, when):
    os.utime(path, (when, when))


def rows(path):
    frame, payload = path.read_bytes().split(b"\n", 1)
    magic, length, _checksum = frame.split(b"\t")
    assert magic == b"keel.cache.v2" and int(length) == len(payload)
    return [line.split(b"\t") for line in payload.splitlines()]


def apfs_clone_id(path):
    # ATTR_CMNEXT_CLONEID is in forkattr and requires FSOPT_ATTR_CMN_EXTENDED.
    attrs = struct.pack("=HHIIIII", 5, 0, 0, 0, 0, 0, 0x100)
    buffer = ctypes.create_string_buffer(32)
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.getattrlist(os.fsencode(path), attrs, buffer, len(buffer), 0x20):
        error = ctypes.get_errno()
        if error in (errno.ENOTSUP, errno.EINVAL):
            return None
        raise OSError(error, os.strerror(error), path)
    return struct.unpack_from("=IQ", buffer.raw)[1]


class AtomicCacheTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.compiler = Path(os.environ["KOVA_BIN"]).resolve()
        cls.env = {
            **os.environ, "KOVA_STD_DIR": str(ROOT / "std"), "KEEL_STD_DIR": str(ROOT / "std"),
            "KEEL_RT_LIB": str(cls.compiler.parent / "libkeel_rt.a"),
            "KEEL_BACKEND_RSP": os.environ.get("KEEL_BACKEND_RSP",
                                              str(cls.compiler.parent / "keel_backend_libs.rsp")),
            "KOVA_CACHE_MIN_FREE_BYTES": "0", "KOVA_CACHE_MAX_BYTES": "24GiB",
            "KOVA_CACHE_TARGET_BYTES": "16GiB", "KOVA_CACHE_GC_INTERVAL_SECONDS": "300",
        }
        harness_dir = tempfile.TemporaryDirectory(prefix="kova-atomic-cas-harness-")
        cls.addClassCleanup(harness_dir.cleanup)
        cls.harness = stage(cls.compiler, Path(harness_dir.name), cls.env)

    def setUp(self):
        work = tempfile.TemporaryDirectory(prefix="kova-atomic-cas-")
        self.addCleanup(work.cleanup)
        self.work = Path(work.name).resolve()
        self.cache = self.work / "cache"
        self.env = {**self.env, **dict.fromkeys(
            ("KOVA_CACHE_DIR", "KEEL_CACHE_DIR", "KEEL_GLOBAL_CACHE_DIR"), str(self.cache))}

    def invoke(self, args, *, env=None):
        result = subprocess.run(args, env=env or self.env, cwd=self.work, text=True,
                                capture_output=True, timeout=120)
        self.assertEqual(result.returncode, 0, (args, result.stdout, result.stderr))
        return result.stdout.strip()

    def run_harness(self, action, *arguments, env=None):
        return self.invoke([self.harness, action, self.cache, *arguments], env=env)

    def gc_result(self, maximum, target, *extra):
        return subprocess.run([self.compiler, "cache", "gc", "--max-bytes", str(maximum),
                               "--target-bytes", str(target), *extra], env=self.env, cwd=self.work,
                              text=True, capture_output=True, timeout=120)

    def gc(self, maximum, target, *extra):
        result = self.gc_result(maximum, target, *extra)
        self.assertEqual(result.returncode, 0, (result.stdout, result.stderr))
        return result.stdout.strip()

    def seed(self, name, payload):
        data = self.work / "payload"
        data.write_bytes(payload)
        action = self.cache / self.run_harness("seed", name, data)
        digest = rows(action)[2][0].decode()
        return action, self.cache / "cas" / digest[:2] / digest

    def test_host_artifact_cache_unit_suite(self):
        self.invoke([self.harness])

    @unittest.skipUnless(sys.platform == "darwin", "requires macOS dyld interposition")
    def test_manifest_publication_requires_payload_and_header_barriers(self):
        shim = self.work / "cache_publish_fault.dylib"
        self.invoke(["cc", "-dynamiclib", ROOT / "tests/cache_fs_probe.c", "-o", shim])
        data = self.work / "durable-payload"
        data.write_bytes(b"durability")
        for fault in ("staged", "directory"):
            with self.subTest(fault=fault):
                result = subprocess.run([self.harness, "seed", self.cache, fault, data],
                                        env={**self.env, "DYLD_INSERT_LIBRARIES": str(shim),
                                             "KOVA_TEST_PUBLISH_FAULT": fault,
                                             "KEEL_CAS_DURABLE_FSYNC": "1"},
                                        text=True, capture_output=True, timeout=120)
                self.assertNotEqual(result.returncode, 0, result.stdout)
                self.assertIn("cannot publish cache file cas/", result.stdout)
                self.assertEqual(self.run_harness("hit", fault), "miss")
        # The header was visible when its directory sync failed. A subsequent
        # publisher must commit both bindings before it can use the payload.
        blob, = (path for path in self.cache.glob("cas/??/*") if path.is_file())
        header_parent = self.cache / "cas/v2/integrity" / blob.parent.name
        for parent in (blob.parent, header_parent):
            with self.subTest(blocked_parent=parent):
                result = subprocess.run([self.harness, "seed", self.cache, "reuse", data],
                                        env={**self.env, "DYLD_INSERT_LIBRARIES": str(shim),
                                             "KOVA_TEST_BLOCKED_PARENT": str(parent.resolve()),
                                             "KEEL_CAS_DURABLE_FSYNC": "1"},
                                        text=True, capture_output=True, timeout=120)
                self.assertNotEqual(result.returncode, 0, result.stdout)
                self.assertIn("cannot sync cache file parent cas/", result.stdout)
                self.assertEqual(self.run_harness("hit", "reuse"), "miss")
        # Default zero-fsync fastpath skips fsync barriers on local regenerable CAS.
        fresh_data = self.work / "fastpath-payload"
        fresh_data.write_bytes(b"fastpath-fresh-payload")
        for key, payload_path in (("fastpath-no-fsync-fresh", fresh_data), ("fastpath-no-fsync-reuse", data)):
            self.run_harness("seed", key, payload_path,
                             env={**self.env, "DYLD_INSERT_LIBRARIES": str(shim),
                                  "KOVA_TEST_PUBLISH_FAULT": "staged",
                                  "KOVA_TEST_BLOCKED_PARENT": str(blob.parent.resolve())})
            self.assertEqual(self.run_harness("hit", key), "hit")
        action, blob = self.seed("recovered", data.read_bytes())
        self.assertTrue(action.is_file() and blob.is_file())
        self.assertEqual(self.run_harness("hit", "recovered"), "hit")

    def test_corrupt_or_truncated_records_and_missing_blobs_are_misses(self):
        for failure in ("record", "same-size", "truncated", "missing", "metadata", "integrity"):
            data = ("payload-" + failure).encode()
            action, blob = self.seed(failure, data)
            self.assertEqual(self.run_harness("hit", failure), "hit")
            if failure in ("missing", "metadata"):
                if failure == "metadata":
                    digest = rows(action)[1][0].decode()
                    blob = self.cache / "cas" / digest[:2] / digest
                if os.name == "nt":
                    blob.chmod(0o600)
                blob.unlink()
            else:
                corrupt = action if failure == "record" else blob
                if failure == "integrity":
                    corrupt = self.cache / "cas/v2/integrity" / blob.parent.name / blob.name
                original = corrupt.read_bytes()
                corrupt.chmod(0o600)
                corrupt.write_bytes(original[:-1] if failure in ("record", "truncated")
                                    else bytes([original[0] ^ 1]) + original[1:])
            self.assertEqual(self.run_harness("hit", failure), "miss", failure)
            self.seed(failure, data)
            self.assertEqual(self.run_harness("hit", failure), "hit", failure)

    @unittest.skipIf(os.name == "nt", "requires POSIX locks")
    def test_debounced_hits_hysteresis_orphans_and_locked_gc(self):
        import fcntl

        cold, cold_blob = self.seed("cold", b"c" * 8192)
        hot, hot_blob = self.seed("hot", b"h" * 8192)
        stamp = time.time() - 7200
        set_mtime(cold, stamp + 10)
        set_mtime(hot, stamp)
        self.assertEqual(self.run_harness("hit", "hot"), "hit")
        refreshed = hot.stat().st_mtime_ns
        self.assertGreater(refreshed, cold.stat().st_mtime_ns)
        self.assertEqual(self.run_harness("hit", "hot"), "hit")
        self.assertEqual(hot.stat().st_mtime_ns, refreshed)

        temporary = self.cache / "cas/v2/tmp"
        stale = temporary / "abandoned.tmp"
        stale.write_bytes(b"unfinished")
        set_mtime(stale, stamp)
        fresh = temporary / "recent.tmp"
        fresh.write_bytes(b"recent")
        for lock, mode in (("gc.lock", fcntl.LOCK_EX), ("gc.active", fcntl.LOCK_SH)):
            with (self.cache / lock).open("a+b") as held:
                fcntl.flock(held, mode | fcntl.LOCK_NB)
                busy = self.gc_result(15000, 10000, "--format", "json")
                self.assertEqual(busy.returncode, 75)
                self.assertEqual(json.loads(busy.stdout), {"status": "busy", "lock": lock})
                busy = self.gc_result(15000, 10000)
                self.assertEqual(busy.returncode, 75)
                self.assertIn(lock, busy.stdout)
                self.assertTrue(cold.exists() and stale.exists())

        self.assertIn("gc complete", self.gc(40000, 10000))
        self.assertTrue(cold.is_file(), "below high watermark, low watermark alone must not evict")
        self.assertFalse(stale.exists())
        self.assertTrue(fresh.is_file())
        self.assertIn("gc complete", self.gc(15000, 10000))
        self.assertFalse(cold.exists() or cold_blob.exists())
        self.assertTrue(hot.is_file() and hot_blob.is_file())
        self.assertEqual(self.run_harness("hit", "hot"), "hit")
        size = sum(file.stat().st_size for file in self.cache.rglob("*") if file.is_file())
        self.assertLessEqual(size, 10000)

    def test_free_space_floor_and_opportunistic_sweep(self):
        action, blob = self.seed("pressure", b"p" * 8192)
        if os.name != "nt":
            free = os.statvfs(self.cache)
            impossible_floor = (free.f_bavail + 32768) * free.f_frsize
            self.assertIn("gc complete", self.gc(40000, 10000, "--min-free-bytes", str(impossible_floor)))
            self.assertFalse(action.exists() or blob.exists())
            action, blob = self.seed("pressure", b"p" * 8192)
        env = {**self.env, "KOVA_CACHE_GC_INTERVAL_SECONDS": "0", "KOVA_CACHE_MAX_BYTES": "100",
               "KOVA_CACHE_TARGET_BYTES": "0"}
        source = self.work / "main.kova"
        source.write_text("fn main() -> i64 { return 0 }\n")
        self.invoke([self.compiler, "build", source, "--opt=0", "-o", self.work / "program"], env=env)
        deadline = time.monotonic() + 15
        while (action.exists() or blob.exists()) and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertFalse(action.exists() or blob.exists())

    @unittest.skipIf(os.name == "nt", "requires POSIX locks")
    def test_concurrent_hits_only_refresh_a_stale_entry_once(self):
        import fcntl

        action, _ = self.seed("concurrent-hit", b"debounce")
        set_mtime(action, time.time() - 7200)
        old = action.stat().st_mtime_ns
        env = self.env
        if sys.platform == "darwin":
            shim = self.work / "cache_fs.dylib"
            self.invoke(["cc", "-dynamiclib", ROOT / "tests/cache_fs_probe.c", "-o", shim])
            trace = self.work / "touch.log"
            env = {**env, "DYLD_INSERT_LIBRARIES": str(shim), "KOVA_TEST_TOUCH_LOG": str(trace)}

        def hit(_):
            return self.run_harness("hit", "concurrent-hit", env=env)

        with ThreadPoolExecutor(max_workers=8) as readers:
            with action.open("rb") as entry:
                fcntl.flock(entry, fcntl.LOCK_EX | fcntl.LOCK_NB)
                self.assertEqual(list(readers.map(hit, range(8))), ["hit"] * 8)
                self.assertEqual(action.stat().st_mtime_ns, old)
            self.assertEqual(list(readers.map(hit, range(8))), ["hit"] * 8)
            new = action.stat().st_mtime_ns
            self.assertGreater(new, old)
            self.assertEqual(list(readers.map(hit, range(8))), ["hit"] * 8)
        self.assertEqual(action.stat().st_mtime_ns, new)
        if sys.platform == "darwin":
            self.assertEqual(trace.read_text(), "touch\n")

    def test_developer_gc_respects_compiler_publication_pin(self):
        data = self.work / "payload"
        data.write_bytes(b"blob awaiting its manifest")
        ready = self.work / "published"
        args = [sys.executable, ROOT / "scripts/kova_dev.py", "cache-gc", "--max-mib", "0", "--json"]
        with subprocess.Popen([self.harness, "pin-blob", self.cache, data, ready], env=self.env,
                              cwd=self.work, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, text=True) as publisher:
            try:
                deadline = time.monotonic() + 15
                while not ready.is_file() and publisher.poll() is None and time.monotonic() < deadline:
                    time.sleep(0.01)
                self.assertTrue(ready.is_file(), "compiler did not publish the pinned blob")
                blob = self.cache / ready.read_text()
                self.assertTrue(blob.is_file())
                result = subprocess.run(args, env=self.env, cwd=self.work, text=True,
                                        capture_output=True, timeout=120)
                self.assertEqual(result.returncode, 75, (result.stdout, result.stderr))
                self.assertEqual(json.loads(result.stdout), {"status": "busy", "lock": "gc.active"})
                native = self.gc_result(0, 0, "--format", "json")
                self.assertEqual(native.returncode, 75)
                self.assertEqual(json.loads(native.stdout), {"status": "busy", "lock": "gc.active"})
                self.assertTrue(blob.is_file())
            finally:
                stdout, stderr = publisher.communicate(input="release\n", timeout=15)
                self.assertEqual(publisher.returncode, 0, (stdout, stderr))
        if os.name == "nt":
            self.gc(0, 0)  # Native GC can unlink sealed files on Windows.
        else:
            self.assertGreater(json.loads(self.invoke(args))["removed_files"], 0)
        self.assertFalse(blob.exists())
        self.assertTrue((self.cache / "gc.active").is_file() and (self.cache / "gc.lock").is_file())

    @unittest.skipUnless(sys.platform == "darwin", "requires macOS dyld interposition")
    def test_free_space_floor_rechecks_after_shared_payload_unlinks(self):
        shim = self.work / "cache_fs.dylib"
        self.invoke(["cc", "-dynamiclib", ROOT / "tests/cache_fs_probe.c", "-o", shim])
        entries = []
        for index in range(3):
            action, blob = self.seed(str(index), os.urandom(256 * 1024))
            materialized = self.work / f"program-{index}"
            self.run_harness("clone", blob.relative_to(self.cache).as_posix(), materialized)
            entries.append((action, blob, materialized))
        # Model a filesystem whose free blocks stay below the floor as blobs
        # are unlinked. Even the first deletion exceeds the logical deficit.
        completed = self.invoke([self.compiler, "cache", "gc", "--max-bytes", "2MiB",
                                 "--target-bytes", "2MiB", "--min-free-bytes", "1"],
                                env={**self.env, "DYLD_INSERT_LIBRARIES": str(shim),
                                     "KOVA_TEST_NO_SPACE_RECLAIMED": "1"})
        self.assertIn("gc complete", completed)
        for action, blob, materialized in entries:
            self.assertFalse(action.exists() or blob.exists())
            self.assertEqual(materialized.stat().st_size, 256 * 1024)

    def test_four_newest_abi_generation_roots_keep_transitive_objects(self):
        generations = []
        for index in range(6):
            files = [self.cache / path for path in self.run_harness("generation", str(index)).splitlines()]
            set_mtime(files[0], time.time() - (6 - index) * 60)
            generations.append(files)
        self.gc(0, 0)
        for index, files in enumerate(generations):
            self.assertEqual([path.exists() for path in files], [index >= 2] * 3, files)

    @unittest.skipIf(os.name == "nt", "requires POSIX directory permissions")
    def test_complete_generation_stays_pinned_when_marker_cannot_be_unlinked(self):
        if os.geteuid() == 0:
            self.skipTest("root can unlink files in read-only directories")
        marker, manifest, obj = (
            self.cache / path for path in self.run_harness("generation", "old", "dwarf").splitlines())
        set_mtime(marker, time.time() - 60)
        for index in range(4):
            self.run_harness("generation", str(index))
        files = (marker, manifest, obj, Path(str(obj) + ".digests"), Path(str(obj) + ".dwo"))

        mode = stat.S_IMODE(marker.parent.stat().st_mode)
        marker.parent.chmod(mode & ~0o222)
        try:
            self.gc(0, 0)
            for path in files:
                self.assertTrue(path.is_file(), path)
        finally:
            marker.parent.chmod(mode)

        self.gc(0, 0)
        for path in files:
            self.assertFalse(path.exists(), path)

    def test_incomplete_generation_does_not_displace_complete_seeds(self):
        complete = []
        for index in range(4):
            name = f"complete-{index}"
            complete.extend(self.cache / path for path in self.run_harness("generation", name).splitlines())
        incomplete = []
        for suffix in ("manifest", ".digests", ".o", ".dwo"):
            marker, manifest, obj = (
                self.cache / path for path in self.run_harness("generation", suffix, "dwarf").splitlines())
            damaged = (manifest if suffix == "manifest" else obj if suffix == ".o"
                       else Path(str(obj) + suffix))
            damaged.chmod(0o600)
            damaged.write_bytes(b"corrupted")
            incomplete.extend((marker, manifest, obj, Path(str(obj) + ".dwo")))
        self.gc(0, 0)
        self.assertTrue(all(path.is_file() for path in complete))
        self.assertFalse(any(path.exists() for path in incomplete))

    def test_registration_replaces_an_incomplete_seed(self):
        marker, _, obj = (
            self.cache / path for path in self.run_harness("generation", "old", "dwarf").splitlines())
        new_marker, _, _ = (
            self.cache / path for path in self.run_harness("generation", "new").splitlines())
        original = rows(marker)
        self.run_harness("register-generation", "old", "new")
        self.assertEqual(rows(marker), original)
        dwarf = Path(str(obj) + ".dwo")
        if os.name == "nt":
            dwarf.chmod(0o600)
        dwarf.unlink()
        self.run_harness("register-generation", "old", "new")
        self.assertEqual(rows(marker), rows(new_marker))

    def test_frontend_manifest_keeps_its_snapshot_and_metadata(self):
        action, metadata = self.seed("metadata", b"frontend interface")
        if os.name == "nt":
            action.chmod(0o600)
        action.unlink()
        key = "a" * 64
        kir = "b" * 64
        entry = self.cache / "frontend-v1/entries" / key[:2] / f"{key}.json"
        snapshot = self.cache / "frontend-v1/kir" / kir[:2] / f"{kir}.kbir"
        snapshot.parent.mkdir(parents=True)
        snapshot.write_bytes(b"snapshot")
        entry.parent.mkdir(parents=True)
        entry.write_text(json.dumps({"format": "keel.frontend.v2", "key": key, "kir": kir,
                                     "packages": [{"bmeta": metadata.name}]}))
        self.gc(10000, 0)
        self.assertTrue(all(path.is_file() for path in (entry, snapshot, metadata)))
        self.gc(0, 0)
        self.assertFalse(any(path.exists() for path in (entry, snapshot, metadata)))

    def test_materialization_isolates_writes_and_replaces_destination(self):
        _action, blob = self.seed("clone", os.urandom(256 * 1024))
        original = blob.read_bytes()
        destination = self.work / "program"
        destination.write_bytes(b"obsolete")
        method = self.run_harness("clone", blob.relative_to(self.cache).as_posix(), destination)
        if sys.platform == "darwin":
            clone_id = apfs_clone_id(blob)
            if clone_id is not None:
                self.assertEqual(method, "1")
                self.assertGreater(clone_id, 0)
                self.assertEqual(apfs_clone_id(destination), clone_id)
        else:
            self.assertEqual(method, "0")
        self.assertEqual(destination.read_bytes(), original)
        self.assertNotEqual(destination.stat().st_ino, blob.stat().st_ino)
        if os.name != "nt":
            self.assertEqual(stat.S_IMODE(blob.stat().st_mode), 0o444)
        destination.write_bytes(b"new writable build output")
        self.assertEqual(blob.read_bytes(), original)

    @unittest.skipUnless(sys.platform == "darwin", "requires a second macOS filesystem")
    def test_apfs_clone_falls_back_across_volumes(self):
        mount = self.work / "volume"
        mount.mkdir()
        image = self.work / "fallback.dmg"
        result = subprocess.run(["hdiutil", "create", "-size", "24m", "-fs", "HFS+", image],
                                text=True, capture_output=True, timeout=60)
        if result.returncode:
            self.skipTest(result.stderr.strip())
        result = subprocess.run(["hdiutil", "attach", "-nobrowse", "-mountpoint", mount, image],
                                text=True, capture_output=True, timeout=60)
        if result.returncode:
            self.skipTest(result.stderr.strip())
        self.addCleanup(subprocess.run, ["hdiutil", "detach", mount], check=True, capture_output=True, timeout=60)
        _action, blob = self.seed("cross-volume", b"cross-volume payload")
        self.assertNotEqual(blob.stat().st_dev, mount.stat().st_dev)
        output = mount / "program"
        self.assertEqual(self.run_harness("clone", blob.relative_to(self.cache).as_posix(), output), "0")
        self.assertEqual(output.read_bytes(), blob.read_bytes())
        output.write_bytes(b"isolated")
        self.assertEqual(blob.read_bytes(), b"cross-volume payload")

    @unittest.skipUnless(hasattr(os, "waitid"), "requires POSIX child stop notifications")
    def test_eight_writers_killed_in_staging_with_readers_and_gc(self):
        self.seed("sentinel", b"sentinel")
        rng = random.Random(1375)
        stopped = threading.Event()
        collectors = []
        observed = []
        errors = []
        # Allow two fresh 4 MiB crash orphans and at least one live large blob.
        high, low = 20 << 20, 14 << 20

        def monitor():
            try:
                while not stopped.is_set():
                    count = self.run_harness("audit")
                    if count:
                        observed.append(int(count))
                    collector = self.gc_result(high, low)
                    self.assertIn(collector.returncode, (0, 75), collector)
                    if collector.returncode == 0:
                        collectors.append(True)
            except Exception as error:
                errors.append(error)

        thread = threading.Thread(target=monitor)
        children = {}
        killed = set()
        temporary = self.cache / "cas/v2/tmp"
        thread.start()
        try:
            for worker in range(8):
                data = self.work / f"payload-{worker}"
                data.write_bytes(os.urandom(4 * 1024 * 1024))
                child = subprocess.Popen(
                    ["/bin/sh", "-c", 'read -r start && exec "$@"', "writer",
                     self.harness, "writer", self.cache, str(worker), data],
                    env=self.env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                children[child.pid] = child
            for child in children.values():
                child.stdin.write("start\n")
                child.stdin.flush()
            deadline = time.monotonic() + 90
            while len(killed) < 2 and time.monotonic() < deadline:
                candidates = []
                for path in temporary.glob("*.tmp"):
                    pid = int(path.name.split(".")[1])
                    if pid in children and pid not in killed:
                        candidates.append((pid, path))
                rng.shuffle(candidates)
                for pid, path in candidates:
                    try:
                        os.kill(pid, signal.SIGSTOP)
                        event = os.waitid(os.P_PID, pid, os.WSTOPPED | os.WEXITED | os.WNOWAIT)
                        if event.si_code != os.CLD_STOPPED:
                            continue
                        if path.is_file():
                            os.kill(pid, signal.SIGKILL)
                            killed.add(pid)
                            break
                        os.kill(pid, signal.SIGCONT)
                    except (ProcessLookupError, ChildProcessError):
                        continue
                if all(child.poll() is not None for child in children.values()):
                    break
                time.sleep(0.0005)
            self.assertEqual(len(killed), 2, "did not intercept two writers with unpublished staging files")
            for pid, child in children.items():
                stdout, stderr = child.communicate(timeout=120)
                self.assertEqual(child.returncode, -signal.SIGKILL if pid in killed else 0, (stdout, stderr))
        finally:
            stopped.set()
            for child in children.values():
                if child.poll() is None:
                    child.kill()
                child.communicate()
            thread.join(timeout=125)
        self.assertFalse(errors, errors)
        self.assertTrue(observed and collectors)
        self.assertGreater(int(self.run_harness("audit")), 0)
        orphaned = list(temporary.glob("*.tmp"))
        self.assertEqual({int(path.name.split(".")[1]) for path in orphaned}, killed)
        for path in orphaned:
            set_mtime(path, time.time() - 10)
        self.gc(high, low, "--tmp-max-age", "0s")
        self.assertFalse(list(temporary.glob("*.tmp")))
        self.assertGreater(int(self.run_harness("audit")), 0)


if __name__ == "__main__":
    if len(sys.argv) > 1 and not sys.argv[1].startswith("-"):
        os.environ["KOVA_BIN"] = sys.argv.pop(1)
    unittest.main(verbosity=2)
