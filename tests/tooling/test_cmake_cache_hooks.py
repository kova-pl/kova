"""Exercise the cache options through the project's CMake and CTest entry points."""

import json
import os
from pathlib import Path
import platform
import shutil
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]
PLATFORMS = {"Linux": "linux-x64", "Darwin": "macos-arm64", "Windows": "windows-x64"}
RUNTIME_ARCHIVES = (
    "keel_rt",
    "keel_rt_sys",
    "keel_rt_compact",
    "keel_crypto_rt",
    "keel_rt_obs_stub",
)
FAKE_KOVA = """\
#!@@PYTHON@@
from pathlib import Path
import os
import shutil
import subprocess
import sys
import tempfile

arguments = sys.argv[1:]
if arguments[:1] != ["build"] or "--emit-obj" not in arguments:
    sys.stderr.write(f"fake kova: unsupported invocation: {arguments}\\n")
    sys.exit(2)
try:
    output = Path(arguments[arguments.index("-o") + 1])
except (ValueError, IndexError):
    sys.stderr.write("fake kova: --emit-obj requires -o <path>\\n")
    sys.exit(2)
compiler = os.environ.get("CC") or shutil.which("cc")
if compiler is None:
    sys.stderr.write("fake kova: host C compiler not found\\n")
    sys.exit(2)
with tempfile.TemporaryDirectory() as directory:
    source = Path(directory) / "fake_kova.c"
    symbol = "".join(
        character if character.isalnum() else "_" for character in output.stem
    )
    source.write_text(f"int fake_kova_{symbol};\\n", encoding="utf-8")
    output.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run([compiler, "-c", str(source), "-o", str(output)], check=True)
"""


class CMakeCacheHooksTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="keel cmake cache ")
        self.addCleanup(temporary.cleanup)
        self.work = Path(temporary.name)

    def command(self, *args, succeeds=True, env=None):
        result = subprocess.run(
            args, cwd=ROOT, env=env, capture_output=True, text=True, timeout=120,
        )
        if succeeds:
            self.assertEqual(result.returncode, 0, f"{args}\n{result.stdout}\n{result.stderr}")
        else:
            self.assertNotEqual(result.returncode, 0, result.stdout)
        return result

    @property
    def release_preset(self):
        host = PLATFORMS.get(platform.system())
        if host is None:
            self.skipTest("No project configure preset for this host")
        return f"{host}-release"

    def configure(self, build, *options, succeeds=True, env=None):
        return self.command(
            "cmake", "--preset", self.release_preset, "-B", build, *options,
            succeeds=succeeds, env=env,
        )

    def fake_compiler(self, directory):
        suffix = ".exe" if os.name == "nt" else ""
        compiler = directory / f"compiler{suffix}"
        compiler.write_text(FAKE_KOVA.replace("@@PYTHON@@", sys.executable))
        compiler.chmod(0o755)
        return compiler

    def registered_tests(self, build):
        result = self.command(
            "ctest", "--preset", self.release_preset, "--test-dir", build, "--show-only=json-v1",
        )
        self.assertEqual(result.stderr, "")
        return {test["name"] for test in json.loads(result.stdout)["tests"]}

    def test_regular_test_presets(self):
        data = json.loads((ROOT / "CMakePresets.json").read_text(encoding="utf-8"))
        presets = {preset["name"]: preset for preset in data["testPresets"]}
        expected = {"jobs": 4, "timeout": 300, "noTestsAction": "error"}
        for host in PLATFORMS.values():
            for config in ("release", "debug"):
                with self.subTest(host=host, config=config):
                    regular = presets[f"{host}-{config}"]
                    self.assertEqual(presets[regular["inherits"]]["execution"], expected)
        for option in ("--list-presets=all", "--list-presets=test"):
            self.assertEqual(self.command("cmake", option).stderr, "")

    def test_runtime_cache_rejects_missing_directory_and_archive(self):
        cache = self.work / "runtime"
        option = f"-DKEEL_PREBUILT_RUNTIME_DIR={cache}"
        build = self.work / "build"
        result = self.configure(build, option, succeeds=False)
        self.assertIn("KEEL_PREBUILT_RUNTIME_DIR is not a directory", result.stderr)

        cache.mkdir()
        (cache / "libkeel_rt.a").write_bytes(b"!<arch>\n")
        result = self.configure(build, option, succeeds=False)
        self.assertRegex(result.stderr, r"KEEL_PREBUILT_RUNTIME_DIR is missing (lib)?keel_rt_sys\.(a|lib)")

    def test_default_and_stage1_only_register_same_tests(self):
        default = self.work / "default"
        self.configure(default)
        tests = self.registered_tests(default)
        self.assertIn("keelc_bootstrap_dependencies", tests)
        self.assertIn("keelc_ed25519_tests", tests)
        self.assertIn("keelc_llvm_bridge_worker_cache", tests)
        self.assertIn("keelc_rt_wasm_json_tests", tests)

        cached = self.work / "cached"
        compiler = self.fake_compiler(self.work)
        self.configure(
            cached,
            f"-DKEEL_PREBUILT_STAGE1_COMPILER={compiler}",
            f"-DKEEL_BOOTSTRAP_SEED={self.work / 'missing-seed.bc'}",
        )
        self.assertEqual(self.registered_tests(cached), tests)

    def test_publish_with_cached_runtime_compiler_and_bridge(self):
        cache = self.work / "cache"
        cache.mkdir()
        suffix = ".exe" if os.name == "nt" else ""
        compiler = self.fake_compiler(cache)
        for archive in (*RUNTIME_ARCHIVES, "keel_llvm_bridge", "keel_rt_wasip2"):
            (cache / f"lib{archive}.a").write_bytes(b"!<arch>\n")
        launchers = self.work / "launchers"
        launchers.mkdir()
        for name in ("sccache", "ccache"):
            shutil.copy2(sys.executable, launchers / f"{name}{suffix}")

        build = self.work / "build"
        shared_cache = self.work / "shared cache"
        env = {**os.environ, "KEEL_GLOBAL_CACHE_DIR": str(shared_cache)}
        env.pop("CMAKE_CXX_COMPILER_LAUNCHER", None)
        self.configure(
            build,
            f"-DKEEL_PREBUILT_RUNTIME_DIR={cache}",
            f"-DKEEL_PREBUILT_STAGE1_COMPILER={compiler}",
            f"-DKEEL_PREBUILT_LLVM_BRIDGE={cache / 'libkeel_llvm_bridge.a'}",
            f"-DKEEL_BOOTSTRAP_SEED={self.work / 'missing-seed.bc'}",
            f"-DCMAKE_PROGRAM_PATH={launchers}",
            "-DCMAKE_C_COMPILER_LAUNCHER=",
            "-DKEEL_USE_CCACHE=AUTO",
            env=env,
        )
        tests = self.registered_tests(build)
        self.assertIn("keelc_llvm_bridge_abi_tests", tests)
        self.assertIn("keelc_rt_core_mem_tests", tests)
        self.assertIn("keelc_obsd_help" if os.name == "nt" else "keelc_obs_client_cursor_tests", tests)

        graph = (build / "build.ninja").read_text(encoding="utf-8")
        self.assertNotIn("/src/runtime/", graph.replace("\\", "/"))
        self.assertNotIn("Materializing Stage-1", graph)
        self.assertIn("KEEL_GLOBAL_CACHE_DIR=", graph)
        self.assertIn(shared_cache.name, graph)

        cxx = self.command("ninja", "-C", build, "-t", "commands", "keelc_rt_sync_tests").stdout
        c = self.command("ninja", "-C", build, "-t", "commands", "keelc-seed-boot").stdout
        self.assertIn(f"sccache{suffix}", cxx)
        self.assertNotIn(f"sccache{suffix}", c)

        self.command("cmake", "--build", build, "--target", "kova")
        self.assertFalse((build / f"keelc-seed-boot{suffix}").exists())
        for name in ("stage1-bin/kova", "kova"):
            self.assertEqual((build / f"{name}{suffix}").read_bytes(), compiler.read_bytes())
        for archive in RUNTIME_ARCHIVES:
            candidates = (build / f"lib{archive}.a", build / f"{archive}.lib")
            self.assertTrue(any(path.is_file() for path in candidates), f"{archive} was not copied")
        self.assertTrue((build / "libkova_rt_core.a").is_file())
        self.assertEqual((build / "libkeel_rt_wasip2.a").read_bytes(), b"!<arch>\n")
        self.assertTrue((build / "keel_backend_libs.rsp").is_file())


if __name__ == "__main__":
    unittest.main()
