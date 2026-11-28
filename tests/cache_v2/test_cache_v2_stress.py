"""Run Cache Storage v2 acceptance tests through the public compiler CLI."""

import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import tempfile
import unittest


CACHE_SETTINGS = (
    "BASE_CACHE_DIRS", "CACHE_DIR", "CGU_COUNT", "FRONTEND_CACHE",
    "GLOBAL_CACHE_DIR", "HOT_CACHE_DIR", "IO_PROFILE", "LOCAL_CACHE_DIR",
    "OVERLAY_UPPERDIR", "SCRATCH_DIR", "SHARED_ARCHIVE_DIR",
    "TEST_FORCE_ENOLCK", "TEST_FORCE_TORN_READ",
)
CGU_COUNT = 4
COMMAND_TIMEOUT = 90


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
    """Capture file contents, modes, and identities to detect rewrites."""
    files = {}
    for path in sorted(project.rglob("*")):
        relative = path.relative_to(project)
        if relative.parts[0] == ".git" or not path.is_file():
            continue
        info = path.stat()
        files[relative] = (path.read_bytes(), info.st_mode, info.st_ino, info.st_mtime_ns)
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

    def assert_program(self, output):
        self.assertEqual(command([output], output.parent, self.env).stdout.strip(), "cache-v2")

    def assert_warm_build(self, timings):
        self.assertEqual(timings["frontend_whole_hits"], 1, timings)
        self.assertEqual(timings["cgu_hits"], CGU_COUNT, timings)
        self.assertEqual(timings["cgu_misses"], 0, timings)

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
