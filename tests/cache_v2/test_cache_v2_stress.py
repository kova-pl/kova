"""Run Cache Storage v2 acceptance tests through the public compiler CLI."""

from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import re
import shlex
import stat
import struct
import subprocess
import sys
import tempfile
from threading import Barrier
import time
import unittest


CACHE_SETTINGS = (
    "BASE_CACHE_DIRS", "CACHE_DIR", "CACHE_FULL_VERIFY", "CGU_CACHE", "CGU_COUNT",
    "FRONTEND_CACHE", "GLOBAL_CACHE", "GLOBAL_CACHE_DIR", "HOT_CACHE_DIR", "IO_PROFILE",
    "LOCAL_CACHE_DIR", "OVERLAY_UPPERDIR", "SCRATCH_DIR", "SHARED_ARCHIVE_DIR",
    "TEST_FORCE_ENOLCK", "TEST_FORCE_TORN_READ",
)
CGU_COUNT = 4
COMMAND_TIMEOUT = 90

# Only delay writes to the test pack or its staging file. On the first write,
# the optional marker lets Python interrupt the writer without a timing race.
CACHE_FAULTS = r"""
#define _GNU_SOURCE
#include <dlfcn.h>
#include <errno.h>
#include <fcntl.h>
#include <limits.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/file.h>
#include <sys/stat.h>
#include <unistd.h>

static int is_pack(int fd) {
    const char *target = getenv("CACHE_V2_SLOW_PACK");
    if (!target) return 0;
    char path[PATH_MAX];
#ifdef __APPLE__
    if (fcntl(fd, F_GETPATH, path) < 0) return 0;
#else
    char link[64];
    snprintf(link, sizeof(link), "/proc/self/fd/%d", fd);
    ssize_t length = readlink(link, path, sizeof(path) - 1);
    if (length < 0) return 0;
    path[length] = '\0';
#endif
    size_t prefix = strlen(target);
    return strncmp(path, target, prefix) == 0 && (path[prefix] == '\0' || path[prefix] == '.');
}

#ifdef __APPLE__
static ssize_t slow_write(int fd, const void *bytes, size_t size) {
    ssize_t written = write(fd, bytes, size);
#else
ssize_t write(int fd, const void *bytes, size_t size) {
    ssize_t (*next_write)(int, const void *, size_t) = dlsym(RTLD_NEXT, "write");
    ssize_t written = next_write(fd, bytes, size);
#endif
    if (written > 0 && is_pack(fd)) {
        usleep(3000);
        const char *marker = getenv("CACHE_V2_PAUSE_MARKER");
        if (marker) {
            int ready = open(marker, O_WRONLY | O_CREAT | O_EXCL, 0600);
            if (ready < 0) _exit(125);
            close(ready);
            for (;;) pause();
        }
    }
    return written;
}

static int same_pid_for_compiler(void *caller) {
    const char *binary = getenv("CACHE_V2_SAME_PID");
    Dl_info info;
    if (!binary || !dladdr(caller, &info)) return 0;
    // System libraries must keep their real process identity.
    char path[PATH_MAX];
    return realpath(info.dli_fname, path) && strcmp(path, binary) == 0;
}

static void slow_workspace_metadata(const char *path) {
    const char *workspace = getenv("CACHE_V2_SLOW_WORKSPACE");
    if (!workspace) return;
    size_t prefix = strlen(workspace);
    if (strncmp(path, workspace, prefix) != 0 || (path[prefix] != '\0' && path[prefix] != '/')) return;
    const char *marker = getenv("CACHE_V2_STAT_MARKER");
    if (marker && access(marker, F_OK) != 0) {
        int log = open(marker, O_WRONLY | O_CREAT, 0600);
        if (log >= 0) close(log);
    }
    usleep(3000);
}

#ifdef __APPLE__
#define SLOW_STAT(name) \
    static int slow_##name(const char *path, struct stat *result) { \
        slow_workspace_metadata(path); \
        return name(path, result); \
    }
#else
#define SLOW_STAT(name) \
    int name(const char *path, struct stat *result) { \
        int (*next)(const char *, struct stat *) = dlsym(RTLD_NEXT, #name); \
        slow_workspace_metadata(path); \
        return next(path, result); \
    }
#endif
SLOW_STAT(stat)
SLOW_STAT(lstat)

#ifdef __APPLE__
static pid_t same_pid(void) {
    return same_pid_for_compiler(__builtin_return_address(0)) ? 1 : getpid();
}

static int no_flock(int fd, int how) {
#else
pid_t getpid(void) {
    if (same_pid_for_compiler(__builtin_return_address(0))) return 1;
    pid_t (*next_getpid)(void) = dlsym(RTLD_NEXT, "getpid");
    return next_getpid();
}

int flock(int fd, int how) {
#endif
    const char *marker = getenv("CACHE_V2_FLOCK_MARKER");
    if (marker) {
        int log = open(marker, O_WRONLY | O_CREAT, 0600);
        if (log >= 0) close(log);
        errno = ENOLCK;
        return -1;
    }
#ifdef __APPLE__
    return flock(fd, how);
#else
    int (*next_flock)(int, int) = dlsym(RTLD_NEXT, "flock");
    return next_flock(fd, how);
#endif
}

#ifdef __APPLE__
__attribute__((used, section("__DATA,__interpose")))
static const struct { const void *replacement, *original; } interpose[] = {
    {slow_write, write}, {same_pid, getpid}, {no_flock, flock},
    {slow_stat, stat}, {slow_lstat, lstat},
};
#endif
"""


def command(argv, cwd, env, expected_status=0):
    result = subprocess.run(
        argv, cwd=cwd, env=env, capture_output=True, text=True, timeout=COMMAND_TIMEOUT,
    )
    if result.returncode != expected_status:
        raise AssertionError(
            f"{argv!r} in {cwd} exited {result.returncode}, expected {expected_status}\n"
            f"stdout:\n{result.stdout}\nstderr:\n{result.stderr}"
        )
    return result


def cache_json(output):
    for line in output.splitlines():
        if line.startswith("{"):
            record = json.loads(line)
            if "cache_io" in record:
                return record
    raise AssertionError(f"missing cache I/O JSON in {output!r}")


def workspace_files(project):
    """Capture workspace contents and metadata, excluding Git bookkeeping."""
    files = {}
    for path in [project, *sorted(project.rglob("*"))]:
        relative = path.relative_to(project)
        if relative.parts[:1] == (".git",):
            continue
        info = path.stat()
        content = path.read_bytes() if path.is_file() else None
        files[relative] = (content, info.st_mode, info.st_ino, info.st_mtime_ns)
    return files


class CacheV2Tests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="kovar-cache-v2-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.project = self.root / "project"
        self.scratch = self.root / "scratch"
        self.hot = self.root / "hot"
        self.local = self.root / "local"
        self.archive = self.root / "archive"
        self.env = os.environ.copy()
        for prefix in ("KOVAR", "KEEL"):
            for name in CACHE_SETTINGS:
                self.env.pop(f"{prefix}_{name}", None)
        self.env.update(self.settings(
            SCRATCH_DIR=self.scratch, HOT_CACHE_DIR=self.hot, LOCAL_CACHE_DIR=self.local,
            SHARED_ARCHIVE_DIR=self.archive, IO_PROFILE="network-low-io",
            FRONTEND_CACHE=1, CGU_COUNT=CGU_COUNT,
        ))

    def settings(self, **values):
        return {f"{self.brand.upper()}_{key}": str(value) for key, value in values.items()}

    def compiler(self, *args, project=None, env=None, expected_status=0):
        return command(
            [self.binary, *args], project or self.project,
            self.env if env is None else env, expected_status,
        )

    def cache(self, action, *args, project=None, env=None, expected_status=0):
        project = project or self.project
        return self.compiler(
            "cache", action, "--project", project, *args, project=project,
            env=env, expected_status=expected_status,
        )

    def cache_info(self, *args, project=None, env=None):
        return cache_json(self.cache("info", "--json", *args, project=project, env=env).stdout)

    def build(self, output, project=None, env=None):
        project = project or self.project
        result = self.compiler(
            "build", project, "-o", output, "--timings", "--format=json",
            project=project, env=env,
        )
        return cache_json(result.stdout)

    def make_project(self):
        (self.project / "src").mkdir(parents=True)
        (self.project / f"{self.brand}.mod").write_text('.{ name: "app" }\n', encoding="utf-8")
        source = self.project / "src" / f"main.{self.extension}"
        functions = "".join(f"fn value{i}() -> i64 {{ return {i} }}\n" for i in range(32))
        source.write_text(
            'package app\nfn main() -> i64 { println("cache-v2"); return value0() }\n'
            + functions + 'test "cached value" { assert_eq(value0(), 0) }\n',
            encoding="utf-8",
        )
        return source

    def assert_program(self, output, expected="cache-v2"):
        self.assertEqual(command([output], output.parent, self.env).stdout.strip(), expected)

    def assert_warm_build(self, timings):
        self.assertEqual(timings["frontend_whole_hits"], 1, timings)
        self.assertEqual(timings["cgu_hits"], CGU_COUNT, timings)
        self.assertEqual(timings["cgu_misses"], 0, timings)

    def pack_index(self, data):
        self.assertEqual(data[:4], b"KPK1")
        self.assertEqual(data[-4:], b"KEND")
        footer = len(data) - 92
        table, table_size, archive_size = struct.unpack_from("<QQQ", data, footer)
        self.assertEqual(table + table_size, footer)
        self.assertLessEqual(64 + archive_size, table)
        self.assertEqual(data[64:72], b"!<arch>\n")
        entries = {}
        row = table
        while row < footer:
            name_size, offset, size = struct.unpack_from("<QQQ", data, row)
            self.assertGreaterEqual(offset, 64)
            self.assertEqual(offset % 64, 0)
            self.assertLessEqual(offset + size, table)
            row += 24
            self.assertRegex(data[row:row + 64], rb"^[0-9a-f]{64}$")
            row += 64
            name = data[row:row + name_size].decode("utf-8")
            self.assertNotIn(name, entries)
            entries[name] = (offset, size)
            row += name_size
        self.assertEqual(row, footer)
        self.assertIn("base-tree.manifest", entries)
        return table, entries

    def fault_environment(self, **faults):
        source = self.root / "cache_faults.c"
        source.write_text(CACHE_FAULTS, encoding="utf-8")
        library = self.root / "cache_faults.so"
        cc = shlex.split(os.environ.get("CC", "cc"))
        flags, libraries, preload = {
            "darwin": (["-dynamiclib"], [], "DYLD_INSERT_LIBRARIES"),
            "linux": (["-shared", "-fPIC"], ["-ldl"], "LD_PRELOAD"),
        }[sys.platform]
        command([*cc, *flags, source, "-o", library, *libraries], self.root, self.env)
        env = {key: value for key, value in self.env.items() if not key.startswith("CACHE_V2_")}
        env[preload] = str(library)
        env.update({f"CACHE_V2_{key}": str(value) for key, value in faults.items()})
        return env

    def test_cache_zones_precedence_and_workspace_delivery(self):
        self.make_project()
        base = self.root / "base.kpk"
        config = self.project / f"zones.{self.extension}"
        config.write_text('scratch = "../configured-scratch"\nio_profile = overlay-sandbox\n',
                          encoding="utf-8")
        env = {**self.env, **self.settings(IO_PROFILE="hdd", BASE_CACHE_DIRS=base)}
        info = self.cache_info("--io-profile", "network-low-io", env=env)
        io = info["cache_io"]
        self.assertEqual(io["io_profile"], "network-low-io")
        self.assertEqual(io["zones"], {
            "workspace": {"path": str(self.project), "storage": "virtual_ro_tree"},
            "scratch": {"path": str(self.scratch), "storage": "loose_mmap"},
            "hot_exec": {"path": str(self.hot), "storage": "loose_mmap"},
            "cold_shared": {"path": str(self.archive), "storage": "stream_bundle"},
        })
        self.assertEqual(io["read_only_base_dirs"], [{"path": str(base), "storage": "immutable_pack"}])
        self.assertEqual(Path(info["local_cache"]).parent, self.local / "workspaces")
        self.assertEqual(self.cache_info(env=env)["cache_io"]["io_profile"], "hdd")
        for key in self.settings(SCRATCH_DIR="", IO_PROFILE=""):
            env.pop(key)
        configured = self.cache_info(env=env)["cache_io"]
        self.assertEqual(configured["io_profile"], "overlay-sandbox")
        self.assertEqual(configured["zones"]["scratch"]["path"], str(self.root / "configured-scratch"))

        before = workspace_files(self.project)
        for action in ("check", "run", "test"):
            with self.subTest(action=action):
                self.compiler(action, self.project)
                self.assertEqual(workspace_files(self.project), before)
        output = self.project / "program"
        io = self.build(output)["cache_io"]
        self.assertGreater(io["source_files_read"], 0)
        self.assertGreater(io["stat_count"], 0)
        self.assertEqual(io["cross_zone_sequential_bytes"], output.stat().st_size)
        self.assertTrue(output.stat().st_mode & stat.S_IXUSR)
        self.assert_program(output)
        after = workspace_files(self.project)
        del after[output.relative_to(self.project)]
        before.pop(Path("."))
        after.pop(Path("."))  # The final delivery adds a directory entry at the workspace root.
        self.assertEqual(after, before)
        self.assertFalse(list(self.hot.rglob("*.dwo")), "low I/O unexpectedly produced split DWARF")

    def test_enolck_fallback_still_publishes_reusable_cache(self):
        self.make_project()
        output = self.root / "program"
        normal = self.build(output)
        self.assertEqual(normal["cgu_misses"], CGU_COUNT, normal)
        self.assertTrue(list(self.scratch.rglob("*.lock")), "control build did not acquire cache locks")

        scratch = self.root / "degraded-scratch"
        hot = self.root / "degraded-hot"
        env = {**self.env, **self.settings(SCRATCH_DIR=scratch, HOT_CACHE_DIR=hot, TEST_FORCE_ENOLCK=1)}
        degraded = self.build(output, env=env)
        self.assertEqual(degraded["cgu_misses"], CGU_COUNT, degraded)
        self.assert_program(output)
        self.assert_warm_build(self.build(output, env=env))
        self.assertFalse(list(scratch.rglob("*.lock")), "ENOLCK fallback created cache locks")

    @unittest.skipUnless(sys.platform in ("darwin", "linux"), "write injection needs dyld or ld.so")
    def test_cache_file_interrupted_slow_pack_publication(self):
        self.make_project()
        record = self.hot / "ac" / "ab" / "record"
        record.parent.mkdir(parents=True)
        payload = b"slow pack payload\n" * 400_000
        record.write_bytes(payload)
        pack = self.root / "interrupted.kpk"
        marker = self.root / "writer-paused"
        env = self.fault_environment(SLOW_PACK=pack)
        argv = [self.binary, "cache", "seal", pack, "--project", self.project]
        with subprocess.Popen(
            argv, cwd=self.project, env={**env, "CACHE_V2_PAUSE_MARKER": str(marker)},
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        ) as writer:
            try:
                deadline = time.monotonic() + COMMAND_TIMEOUT
                while not marker.exists():
                    if writer.poll() is not None or time.monotonic() >= deadline:
                        if writer.poll() is None:
                            writer.kill()
                        stdout, stderr = writer.communicate()
                        self.fail(f"writer never reached the pause (exit {writer.returncode})\n{stdout}\n{stderr}")
                    time.sleep(0.01)
                self.assertFalse(pack.exists(), "the first write reached the public pack path")
                partial, = self.root.glob(f"{pack.name}.*.tmp")
                self.assertRegex(partial.name, r"\.[0-9a-f]{32}\.tmp$")
                self.assertEqual(partial.read_bytes()[:4], b"KPK1")
                self.assertLess(partial.stat().st_size, len(payload))
            finally:
                if writer.poll() is None:
                    writer.kill()
                writer.communicate(timeout=COMMAND_TIMEOUT)

        self.assertFalse(pack.exists(), "killed writer published a pack")
        self.assertTrue(partial.exists(), "test did not leave a staging file to recover past")
        self.cache("seal", pack, env=env)
        data = pack.read_bytes()
        _, entries = self.pack_index(data)
        offset, size = entries[record.relative_to(self.hot).as_posix()]
        self.assertEqual(data[offset:offset + size], payload)
        self.assertFalse(pack.stat().st_mode & stat.S_IWUSR)
        self.assertEqual(list(self.root.glob(f"{pack.name}.*.tmp")), [partial])

        inode = pack.stat().st_ino
        record.write_bytes(b"replacement")
        duplicate = self.cache("seal", pack, expected_status=1)
        self.assertIn("pack output already exists", duplicate.stderr)
        self.assertEqual(pack.stat().st_ino, inode)
        self.assertEqual(pack.read_bytes(), data)

    def test_cache_storage_rejects_corrupt_kpk1_and_rebuilds(self):
        self.make_project()
        output = self.root / "program"
        self.build(output)
        pack = self.root / "valid.kpk"
        self.cache("seal", pack)
        data = pack.read_bytes()
        table, entries = self.pack_index(data)
        cgus = sorted(name for name in entries if name.startswith("cas/") and name.endswith(".o"))
        self.assertEqual(len(cgus), CGU_COUNT)
        self.assertTrue(any(name.endswith(".kir") for name in entries))
        self.assertTrue(any(name.endswith(".bmeta") for name in entries))

        def flip_byte(offset):
            return data[:offset] + bytes([data[offset] ^ 1]) + data[offset + 1:]

        truncated = self.root / "truncated.kpk"
        truncated.write_bytes(data[:-1])
        bad_table = self.root / "bad-table.kpk"
        bad_table.write_bytes(flip_byte(table))
        bad_object = self.root / "bad-object.kpk"
        object_offset, object_size = entries[cgus[0]]
        bad_object.write_bytes(flip_byte(object_offset))

        for label, bases, misses, frontend_hits in (
            ("valid", [pack], 0, 1),
            ("truncated", [truncated], CGU_COUNT, 0),
            ("bad table", [bad_table], CGU_COUNT, 0),
            ("bad object", [bad_object], 1, 1),
            ("fallback", [truncated, bad_table, pack], 0, 1),
        ):
            with self.subTest(pack=label):
                hot = self.root / f"hot-{label.replace(' ', '-')}"
                env = {**self.env, **self.settings(
                    BASE_CACHE_DIRS=os.pathsep.join(map(str, bases)), HOT_CACHE_DIR=hot,
                )}
                timings = self.build(output, env=env)
                self.assertEqual(timings["frontend_whole_hits"], frontend_hits, timings)
                self.assertEqual(timings["cgu_misses"], misses, timings)
                self.assertEqual(timings["cgu_hits"], CGU_COUNT - misses, timings)
                self.assert_program(output)
                if bases == [bad_object]:
                    self.assertEqual((hot / cgus[0]).read_bytes(), data[object_offset:object_offset + object_size])
                self.assert_warm_build(self.build(output, env=env))
        self.assertEqual(pack.read_bytes(), data)

    def test_cache_bundle_round_trip_gc_and_corruption(self):
        self.make_project()
        program = self.root / "program"
        self.build(program)
        ref = ("--workspace", "app", "--branch", "main", "--client", "test-client")
        env = {**self.env, **self.settings(TEST_FORCE_ENOLCK=1)}
        old = self.cache("push", *ref, env=env).stdout.strip()
        current = self.cache("push", *ref, env=env).stdout.strip()
        self.assertRegex(current, r"^[0-9a-f]{64}-[0-9a-f]{32}\.kbs$")
        self.assertNotEqual(current, old)
        slot = self.archive / "refs" / "app" / "main" / "test-client.json"
        self.assertEqual(json.loads(slot.read_text(encoding="utf-8")), {"bundle": current})
        self.cache("gc", "--max-age", "0", env=env)
        bundle, = (self.archive / "bundles").iterdir()
        self.assertEqual(bundle.name, current)
        data = bundle.read_bytes()
        self.assertEqual(data[:4], b"KSB1")

        pull_env = {**env, **self.settings(HOT_CACHE_DIR=self.root / "pulled-hot")}
        pulled = self.cache("pull", *ref, env=pull_env).stdout.strip()
        self.assertRegex(pulled, r"^pulled [1-9][0-9]* bytes$")
        self.assert_warm_build(self.build(program, env=pull_env))
        self.assert_program(program)

        bundle.chmod(bundle.stat().st_mode | stat.S_IWUSR)
        bundle.write_bytes(data[:-1] + bytes([data[-1] ^ 1]))
        rejected_hot = self.root / "rejected-hot"
        bad_env = {**env, **self.settings(HOT_CACHE_DIR=rejected_hot)}
        rejected = self.cache("pull", *ref, env=bad_env, expected_status=1)
        self.assertIn("bundle checksum", rejected.stderr)
        self.assertFalse(list(rejected_hot.rglob("*")), "corrupt bundle published entries or left staging files")

    @unittest.skipUnless(sys.platform in ("darwin", "linux"), "PID and flock injection need dyld or ld.so")
    def test_cache_bundle_eight_clients_with_same_pid_and_editor_saves(self):
        self.make_project()
        rounds = int(os.environ.get("CACHE_V2_BUNDLE_ROUNDS", "500"))
        self.assertGreater(rounds, 0, "CACHE_V2_BUNDLE_ROUNDS must be positive")
        clients = 8
        record = self.hot / "ac" / "ab" / "record"
        record.parent.mkdir(parents=True)
        flock_marker = self.root / "flock-called"
        env = self.fault_environment(SAME_PID=self.binary.resolve(), FLOCK_MARKER=flock_marker)
        barrier = Barrier(clients, timeout=COMMAND_TIMEOUT)

        def exchange(client):
            client_name = f"client-{client}"
            ref = ("--workspace", "app", "--branch", "main", "--client", client_name)
            pull_hot = self.root / f"pulled-{client_name}"
            pull_env = {**env, **self.settings(HOT_CACHE_DIR=pull_hot)}
            staged = record.with_suffix(f".{client_name}.tmp")
            sequence = record.with_name(client_name)
            sequence_stage = sequence.with_suffix(".tmp")
            bundle_names = []
            barrier.wait()
            for round_number in range(rounds):
                row = f"{client}:{round_number}:cache-v2\n".encode()
                sequence_stage.write_bytes(row)
                os.replace(sequence_stage, sequence)
                staged.write_bytes(row * 4096)
                os.replace(staged, record)
                bundle_name = self.cache("push", *ref, env=env).stdout.strip()
                self.assertRegex(bundle_name, r"^[0-9a-f]{64}-[0-9a-f]{32}\.kbs$")
                self.cache("pull", *ref, env=pull_env)
                self.assertEqual((pull_hot / sequence.relative_to(self.hot)).read_bytes(), row)
                payload = (pull_hot / record.relative_to(self.hot)).read_bytes()
                first_line = payload.partition(b"\n")[0]
                expected = rb"([0-7]):([0-9]+):cache-v2"
                match = re.fullmatch(expected, first_line)
                self.assertIsNotNone(match, (client_name, round_number, first_line))
                self.assertLess(int(match[2]), rounds)
                self.assertEqual(payload, (first_line + b"\n") * 4096, (client_name, round_number))
                bundle_names.append(bundle_name)
            return bundle_names

        with ThreadPoolExecutor(max_workers=clients) as executor:
            generations = list(executor.map(exchange, range(clients)))
        names = {name for history in generations for name in history}
        self.assertEqual(len(names), clients * rounds)
        self.assertEqual({path.name for path in (self.archive / "bundles").iterdir()}, names)
        self.assertFalse(list(self.archive.rglob("*.tmp")), "archive retained staging files")
        self.assertFalse(flock_marker.exists(), "stream bundle operations attempted flock")

        refs = self.archive / "refs" / "app" / "main"
        self.assertEqual(sorted(path.name for path in refs.iterdir()),
                         [f"client-{client}.json" for client in range(clients)])
        for client, history in enumerate(generations):
            slot = refs / f"client-{client}.json"
            self.assertEqual(json.loads(slot.read_text(encoding="utf-8")), {"bundle": history[-1]})

    @unittest.skipUnless(sys.platform in ("darwin", "linux"), "metadata injection needs dyld or ld.so")
    def test_slow_workspace_incremental_build_and_test(self):
        main = self.make_project()
        main.write_text(
            'package app\nimport pkg1.{value1}\n'
            'fn main() -> i64 { if value1() == 0 { println("before") } else { println("after") }; return 0 }\n'
            'test "leaf value" { assert_eq(value1() / 2, 0) }\n', encoding="utf-8",
        )
        for number in range(1, 49):
            following = number + 1
            main.with_name(f"pkg{number}.{self.extension}").write_text(
                f"package pkg{number}\nimport pkg{following}.{{value{following}}}\n"
                f"pub fn value{number}() -> i64 {{ return value{following}() }}\n", encoding="utf-8",
            )
        leaf = main.with_name(f"pkg49.{self.extension}")
        leaf.write_text(
            "package pkg49\nfn private_value() -> i64 { return 0 }\n"
            "pub fn value49() -> i64 { return private_value() }\n", encoding="utf-8",
        )
        stat_marker = self.root / "workspace-stat-delayed"
        env = self.fault_environment(SLOW_WORKSPACE=self.project, STAT_MARKER=stat_marker)
        baseline = self.root / "baseline-program"
        settle_until = time.monotonic() + 3.3
        self.build(baseline, env=env)
        self.assert_program(baseline, "before")
        self.compiler("test", self.project, env=env)
        time.sleep(max(0, settle_until - time.monotonic()))

        leaf.write_text(leaf.read_text(encoding="utf-8").replace("return 0", "return 1"), encoding="utf-8")
        before = workspace_files(self.project)
        output = self.project / "program"
        stat_marker.unlink()
        timings = self.build(output, env=env)
        self.assertTrue(stat_marker.exists(), "metadata delay was not applied to incremental build")
        self.assertEqual(timings["cache_io"]["cross_zone_sequential_bytes"], output.stat().st_size)
        self.assertLess(timings["cache_io"]["source_files_read"], 50, timings)
        self.assert_program(output, "after")
        with_output = workspace_files(self.project)
        before.pop(Path("."))
        self.assertEqual({key: value for key, value in with_output.items()
                          if key not in (Path("."), Path("program"))}, before)

        stat_marker.unlink()
        self.compiler("test", self.project, env=env)
        self.assertTrue(stat_marker.exists(), "metadata delay was not applied to incremental test")
        self.assertEqual(workspace_files(self.project), with_output)

    @unittest.skipIf(sys.platform == "win32", "Git index stat matching needs POSIX file identities")
    def test_virtual_workspace_and_shared_cache_across_16_worktrees(self):
        main_source = self.make_project()
        sources = [main_source]
        for index in range(5):
            name = f"support{index}"
            path = main_source.with_name(f"{name}.{self.extension}")
            path.write_text(f"package {name}\npub fn value() -> i64 {{ return {index} }}\n", encoding="utf-8")
            sources.append(path)

        self.env = {key: value for key, value in self.env.items() if not key.startswith("GIT_")}
        self.env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_SYSTEM=os.devnull)

        def git(*args):
            return command(["git", *args], self.project, self.env).stdout

        git("init", "--quiet", "--template=")
        git("add", "--all")
        git("-c", "user.name=Cache v2", "-c", "user.email=cache@example.invalid",
            "commit", "--quiet", "-m", "Cache v2 fixture")
        git("update-index", "--index-version", "4")
        trees = [self.root / f"worktree-{index:02}" for index in range(16)]
        variant = self.root / "variant"
        for tree in [variant, *trees]:
            git("worktree", "add", "--quiet", "--detach", tree, "HEAD")

        source_relative = main_source.relative_to(self.project)
        edited = main_source.read_text(encoding="utf-8").replace('"cache-v2"', '"cache-wt"')
        self.assertEqual(len(edited.encode("utf-8")), main_source.stat().st_size)
        for tree in [variant, *trees]:
            path = tree / source_relative
            staged = path.with_suffix(".saving")
            staged.write_text(edited, encoding="utf-8")
            os.replace(staged, path)

        settle_until = time.monotonic() + 3.3  # The Git stat fast path has a 3 s racy-clean window.
        self.build(self.root / "pristine-program")
        self.build(self.root / "edited-program", project=variant)
        self.assert_program(self.root / "edited-program", "cache-wt")
        time.sleep(max(0, settle_until - time.monotonic()))

        pack = self.root / "baseline.kpk"
        self.cache("seal", pack)
        data = pack.read_bytes()
        _, entries = self.pack_index(data)
        offset, size = entries["base-tree.manifest"]
        source_oids = {line.split()[1] for line in git(
            "ls-files", "--stage", "--", *(path.relative_to(self.project) for path in sources),
        ).splitlines()}
        manifest_oids = {line.split()[0] for line in data[offset:offset + size].decode().splitlines()[1:]}
        self.assertEqual(manifest_oids, source_oids)

        # Compare fresh indexes while keeping the rest of the inputs (including
        # bundled library sources) identical. A whole hit keeps the loader out
        # of these totals, which isolates the workspace hashing reads.
        with_pack = {**self.env, **self.settings(
            BASE_CACHE_DIRS=pack, LOCAL_CACHE_DIR=self.root / "control-base-local",
        )}
        without_pack = {**self.env, **self.settings(LOCAL_CACHE_DIR=self.root / "control-cold-local")}
        control = self.root / "control-program"
        packed = self.build(control, env=with_pack)
        unpacked = self.build(control, env=without_pack)
        self.assert_warm_build(packed)
        self.assert_warm_build(unpacked)
        bundled_reads = packed["cache_io"]["source_files_read"]
        self.assertEqual(unpacked["cache_io"]["source_files_read"] - bundled_reads, len(sources))

        snapshots = {tree: workspace_files(tree) for tree in trees}
        for base in (pack, None):
            with self.subTest(base=base):
                tier = "hydrate" if base else "compile"
                barrier = Barrier(len(trees), timeout=COMMAND_TIMEOUT)
                hot = self.root / f"shared-{tier}-hot"
                env = {**self.env, **self.settings(
                    HOT_CACHE_DIR=hot, SCRATCH_DIR=self.root / f"shared-{tier}-scratch", TEST_FORCE_ENOLCK=1,
                )}
                if base:
                    env.update(self.settings(BASE_CACHE_DIRS=base))

                def build_worktree(tree):
                    output = self.root / f"{tree.name}-program"
                    barrier.wait()
                    timings = self.build(output, project=tree, env=env)
                    self.assert_program(output, "cache-wt")
                    return timings

                with ThreadPoolExecutor(max_workers=len(trees)) as executor:
                    builds = list(executor.map(build_worktree, trees))
                for tree, timings in zip(trees, builds):
                    with self.subTest(worktree=tree.name):
                        self.assertEqual(workspace_files(tree), snapshots[tree])
                        self.assertEqual(timings["cache_io"]["zones"]["hot_exec"]["path"], str(hot))
                        if base:
                            self.assert_warm_build(timings)
                            self.assertEqual(timings["cache_io"]["source_files_read"], bundled_reads + 1, timings)
                self.assertFalse(list(hot.rglob("*.tmp")), "shared hot cache retained staging files")
                self.assertFalse(list((self.root / f"shared-{tier}-scratch").rglob("*.lock")))
                verify_env = {**env, **self.settings(CACHE_FULL_VERIFY=1)}
                self.assert_warm_build(self.build(self.root / "warm-program", project=trees[0], env=verify_env))
                self.assert_program(self.root / "warm-program", "cache-wt")

        indexes = {
            Path(self.cache_info(project=tree)["local_cache"]) / "stat-index.v2" for tree in trees
        }
        self.assertEqual(len(indexes), len(trees))
        for index in indexes:
            self.assertEqual(index.parent.parent, self.local / "workspaces")
            self.assertTrue(index.is_file(), index)
        self.assertEqual(pack.read_bytes(), data)


def main():
    if len(sys.argv) < 2:
        raise SystemExit(f"usage: {sys.argv[0]} COMPILER [unittest arguments]")
    binary = Path(sys.argv.pop(1)).absolute()
    version = command([binary, "--version"], binary.parent, os.environ).stdout
    match = re.search(r"\b(kovar|keelc?)\b", version, re.IGNORECASE)
    if not match:
        raise SystemExit(f"cannot identify compiler branding from --version: {version!r}")
    CacheV2Tests.binary = binary
    CacheV2Tests.brand = "kovar" if match[1].lower() == "kovar" else "keel"
    CacheV2Tests.extension = "kova" if CacheV2Tests.brand == "kovar" else "keel"
    unittest.main(verbosity=2)


if __name__ == "__main__":
    main()
