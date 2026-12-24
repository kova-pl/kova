"""Zero-network coverage for scripts/kova_dev.py."""

from __future__ import annotations

import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tarfile
import tempfile
import unittest
try:
    import fcntl
except ImportError:
    fcntl = None


ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts/kova_dev.py"
sys.path.insert(0, str(ROOT / "scripts"))
import kova_dev


def git(root: Path, *arguments: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(root), *arguments],
        text=True, capture_output=True, check=True,
    )


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


FAKE_CMAKE = """\
#!@@PYTHON@@
from pathlib import Path
import os
import shutil
import sys

log = Path(os.environ["KOVA_TEST_LOG"])
with log.open("a", encoding="utf-8") as stream:
    stream.write(" ".join(sys.argv[1:]) + "\\n")

if "--build" in sys.argv:
    build = Path(sys.argv[sys.argv.index("--build") + 1])
    suffix = ".exe" if os.name == "nt" else ""
    (build / "stage1-bin").mkdir(parents=True, exist_ok=True)
    compiler = build / f"stage1-bin/kova{suffix}"
    compiler.write_text("#!@@PYTHON@@\\nprint('Kova 9.9.9 test')\\n")
    compiler.chmod(0o755)
    for name in (f"kova{suffix}",):
        shutil.copyfile(compiler, build / name)
        (build / name).chmod(0o755)
    (build / "keel_backend_libs.rsp").write_text("-lm\\n")
    (build / f"kova-obsd{suffix}").write_text("obsd")
    for name in ("libkova_rt.a", "libkova_rt_sys.a", "libkova_rt_c_core.a",
                 "libkova_rt_compact.a", "libkova_crypto_rt.a",
                 "libkova_rt_obs_stub.a", "libkova_llvm_bridge.a"):
        (build / name).write_bytes(b"!<arch>\\n")
    (build / "CTestTestfile.cmake").write_text("# tests\\n")
else:
    build = Path(sys.argv[sys.argv.index("-B") + 1])
    build.mkdir(parents=True, exist_ok=True)
sys.exit(0)
"""


class Fixture(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.work = Path(directory.name)
        self.root = self.work / "repo"
        self.cache = self.work / "cache"
        self.log = self.work / "commands.log"
        self.log.write_text("")
        self.root.mkdir()
        git(self.root, "init", "-q")
        git(self.root, "config", "user.name", "Tooling Test")
        git(self.root, "config", "user.email", "tooling@example.invalid")

        self.write("compiler/compiler.kova", "package compiler\n")
        self.write("compiler/backend/llvm/bridge/llvm_bridge.cpp", "int bridge = 1;\n")
        self.write("compiler/backend/llvm/bridge/llvm_bridge.h", "#define KOVA_LLVM_BRIDGE_ABI_VERSION 1\n")
        self.write("runtime/native/runtime.c", "int runtime = 1;\n")
        self.write("runtime/abi/include/kova/runtime/rt.h", "#define RT 1\n")
        self.write("bootstrap.lock", json.dumps(self.lock_document()))
        self.write("CMakeLists.txt", "cmake_minimum_required(VERSION 3.20)\n")
        self.write("CMakePresets.json", json.dumps(self.presets()))
        self.write("scripts/discover_kova_tests.py",
                   "#!" + sys.executable + "\nimport os\n"
                   "from pathlib import Path\nimport sys\n"
                   "Path(os.environ['KOVA_TEST_LOG']).open('a').write("
                   "'discover ' + ' '.join(sys.argv[1:]) + os.environ.get("
                   "'KEEL_GLOBAL_CACHE_DIR', '') + '\\n')\n"
                   "print('discovered ' + ' '.join(sys.argv[1:]))\n")
        self.bin = self.work / "bin"
        self.bin.mkdir()
        self.cmake = self.write_bin(
            "cmake", FAKE_CMAKE.replace("@@PYTHON@@", sys.executable)
        )
        self.write_bin("ctest", """\
#!{python}
import os
from pathlib import Path
import sys
with Path(os.environ["KOVA_TEST_LOG"]).open("a") as stream:
    stream.write("ctest " + " ".join(sys.argv[1:]) + "\\n")
sys.exit(0)
""".format(python=sys.executable))
        git(self.root, "add", ".")
        git(self.root, "commit", "-q", "-m", "fixture")

    def write(self, relative: str, contents: str | bytes) -> Path:
        path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(contents, str):
            contents = contents.encode()
        path.write_bytes(contents)
        return path

    def write_bin(self, name: str, contents: str) -> Path:
        path = self.bin / name
        path.write_text(contents)
        path.chmod(0o755)
        return path

    def presets(self) -> dict:
        host = kova_dev.host_preset()
        return {
            "version": 6,
            "configurePresets": [
                {"name": "base", "hidden": True, "generator": "Ninja",
                 "binaryDir": "${sourceDir}/build/${presetName}",
                 "cacheVariables": {"CMAKE_BUILD_TYPE": "Release"}},
                {"name": host, "inherits": "base"},
            ],
            "buildPresets": [{"name": host, "configurePreset": host}],
            "testPresets": [{"name": host, "configurePreset": host}],
        }

    def lock_document(self) -> dict:
        target = kova_dev.host_target()
        return {
            "schema_version": 1,
            "stage0_version": "v0.4.3",
            "channel": "stable",
            "native_abi_version": 1,
            "artifacts": {
                name: {
                    "url": f"file://{(self.work / f'kova-{name}.tar.gz').as_posix()}",
                    "sha256": "0" * 64,
                }
                for name in ("linux-x86_64", "linux-aarch64", "macos-arm64", "windows-x86_64")
            },
        }

    def stage0_archive(self, *, tamper: bool = False) -> Path:
        target = kova_dev.host_target()
        archive = self.work / f"kova-{target}.tar.gz"
        suffix = ".exe" if os.name == "nt" else ""
        payload = f"#!{sys.executable}\nprint('Kova stage0 0.4.3')\n".encode()
        with tarfile.open(archive, "w:gz") as package:
            root = tarfile.TarInfo(f"kova-{target}")
            root.type = tarfile.DIRTYPE
            root.mode = 0o755
            package.addfile(root)
            kova = tarfile.TarInfo(f"kova-{target}/bin/kova{suffix}")
            kova.size = len(payload)
            kova.mode = 0o755
            package.addfile(kova, io.BytesIO(payload))
        document = self.lock_document()
        document["artifacts"][target]["sha256"] = (
            "f" * 64 if tamper else sha256(archive)
        )
        self.write("bootstrap.lock", json.dumps(document))
        git(self.root, "add", "bootstrap.lock")
        git(self.root, "commit", "-q", "-m", "stage0 digest")
        return archive

    def environment(self) -> dict[str, str]:
        environment = {
            **os.environ,
            "PATH": str(self.bin) + os.pathsep + os.environ.get("PATH", ""),
            "KOVA_TEST_LOG": str(self.log),
            "KOVA_DEV_CACHE_DIR": str(self.cache),
        }
        environment.pop("KEEL_GLOBAL_CACHE_DIR", None)
        environment.pop("KOVA_STAGE0", None)
        return environment

    def cli(self, *arguments: str) -> subprocess.CompletedProcess:
        command = [sys.executable, "-B", str(SCRIPT), "--root", str(self.root)]
        command.extend(arguments)
        return subprocess.run(
            command, cwd=self.root, env=self.environment(),
            text=True, capture_output=True, check=False,
        )

    def commands(self) -> list[str]:
        return [line for line in self.log.read_text().splitlines() if line]

    def clear_log(self) -> None:
        self.log.write_text("")

    def stage0_file(self) -> Path:
        return self.work / f"kova-{kova_dev.host_target()}.tar.gz"


class LockTests(unittest.TestCase):
    def test_repository_lock_validates(self):
        result = subprocess.run(
            [sys.executable, "-B", str(ROOT / "scripts/bootstrap_lock.py"),
             "validate", "bootstrap.lock"],
            cwd=ROOT, text=True, capture_output=True, check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        document = json.loads((ROOT / "bootstrap.lock").read_text())
        stage0_version = document["stage0_version"]
        self.assertEqual(stage0_version, "v0.0.0-nightly.202612240824")
        self.assertEqual(document["channel"], "preview")
        self.assertEqual(document["release_tag"], stage0_version)
        self.assertEqual(
            document["commit"], "daf1a9dcf87307c885e9e0155c759569ddfc8eb6"
        )
        self.assertTrue(document["linux_static_bootstrap_compatible"])
        expected_digests = {
            "macos-arm64": "a9a7efd6d0798a5db64cc8cc884768225a1211e5b4d2a3048c45d499737f53a6",
            "linux-x86_64": "da74784a912b25e789288b2d98d6851aa701d0f5209fbb1d70e801aa0ebf7345",
            "linux-aarch64": "150d059b47f20523b2524a09afd33a1e3e49f51e47cc826ebdbee9921093c87e",
            "windows-x86_64": "60befee69eb180f85234b3ad528c7c05e45ee82c748282ce15023d74d7eae95f",
        }
        for target, digest in expected_digests.items():
            self.assertRegex(document["artifacts"][target]["sha256"], r"^[0-9a-f]{64}$")
            self.assertEqual(document["artifacts"][target]["sha256"], digest)
            self.assertTrue(document["artifacts"][target]["url"].startswith(
                f"https://github.com/kova-pl/kova/releases/download/{stage0_version}/"
            ))


class Stage0Tests(Fixture):
    def test_ensure_stage0_rejects_invalid_lock(self):
        document = self.lock_document()
        document["native_abi_version"] = 0
        self.write("bootstrap.lock", json.dumps(document))
        result = self.cli("ensure-stage0")
        self.assertEqual(result.returncode, 1)
        self.assertIn("native_abi_version", result.stderr)

    def test_ensure_stage0_file_url_and_digest(self):
        self.stage0_archive()
        result = self.cli("ensure-stage0")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("compiler=", result.stdout)
        self.assertIn("kova=", result.stdout)
        lock = kova_dev.load_lock(self.root)
        compiler = kova_dev.stage0_path(self.cache, lock, kova_dev.host_target())
        self.assertIsNotNone(compiler)
        self.assertTrue(compiler.is_file())

    def test_ensure_stage0_rejects_tampered_digest(self):
        self.stage0_archive(tamper=True)
        result = self.cli("ensure-stage0")
        self.assertEqual(result.returncode, 1)
        self.assertIn("SHA-256 mismatch", result.stderr)
        lock = kova_dev.load_lock(self.root)
        self.assertIsNone(kova_dev.stage0_path(self.cache, lock, kova_dev.host_target()))

    def test_ensure_stage0_offline_miss(self):
        result = self.cli("ensure-stage0", "--offline")
        self.assertEqual(result.returncode, 1)
        self.assertIn("--offline", result.stderr)

    def test_stage0_override(self):
        compiler = self.write_bin("custom-kova", "#!" + sys.executable + "\nprint('custom')\n")
        environment = {**self.environment(), "KOVA_STAGE0": str(compiler)}
        result = subprocess.run(
            [sys.executable, "-B", str(SCRIPT), "--root", str(self.root),
             "ensure-stage0"],
            cwd=self.root, env=environment, text=True, capture_output=True, check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(str(compiler), result.stdout)

    def test_status_reports_cached_stage0_not_override(self):
        compiler = self.write_bin(
            "custom-kova", "#!" + sys.executable + "\nprint('custom')\n"
        )
        environment = {**self.environment(), "KOVA_STAGE0": str(compiler)}
        result = subprocess.run(
            [sys.executable, "-B", str(SCRIPT), "--root", str(self.root),
             "status", "--json"],
            cwd=self.root, env=environment, text=True, capture_output=True, check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["stage0"]["state"], "MISS")

    def test_manually_seeded_slot_without_metadata_is_a_hit(self):
        keys = {
            layer: json.loads(self.cli("status", "--json").stdout)["keys"][key]
            for layer, key in (
                ("compiler", "compiler_cache_key"),
                ("runtime", "runtime_cache_key"),
                ("native_sdk", "native_bridge_key"),
            )
        }
        suffix = ".exe" if os.name == "nt" else ""
        prefix = "" if os.name == "nt" else "lib"
        library = ".lib" if os.name == "nt" else ".a"
        compiler = self.cache / "compiler" / keys["compiler"]
        (compiler / "stage1-bin").mkdir(parents=True)
        (compiler / f"stage1-bin/kova{suffix}").write_text(
            "#!" + sys.executable + "\nprint('seed')\n"
        )
        (compiler / f"stage1-bin/kova{suffix}").chmod(0o755)
        shutil.copyfile(
            compiler / f"stage1-bin/kova{suffix}", compiler / f"kova{suffix}"
        )
        (compiler / f"kova{suffix}").chmod(0o755)
        runtime = self.cache / "runtime" / keys["runtime"]
        runtime.mkdir(parents=True)
        (runtime / f"{prefix}kova_rt{library}").write_bytes(b"!<arch>\n")
        native = self.cache / "native_sdk" / keys["native_sdk"]
        (native / "lib").mkdir(parents=True)
        (native / "lib" / f"{prefix}kova_llvm_bridge{library}").write_bytes(b"!<arch>\n")
        (native / "keel_backend_libs.rsp").write_text("-lm\n")
        (native / "manifest.json").write_text('{"files": []}\n')
        document = json.loads(self.cli("status", "--json").stdout)
        self.assertEqual(document["compiler"]["state"], "HIT")
        self.assertEqual(document["runtime"]["state"], "HIT")
        self.assertEqual(document["native_sdk"]["state"], "HIT")

    def test_manually_seeded_pair_restores_without_cmake(self):
        status = json.loads(self.cli("status", "--json").stdout)
        suffix = ".exe" if os.name == "nt" else ""
        prefix = "" if os.name == "nt" else "lib"
        library = ".lib" if os.name == "nt" else ".a"
        compiler = self.cache / "compiler" / status["keys"]["compiler_cache_key"]
        (compiler / "stage1-bin").mkdir(parents=True)
        script = "#!" + sys.executable + "\nprint('Kova seeded')\n"
        for relative in (f"stage1-bin/kova{suffix}", f"kova{suffix}"):
            path = compiler / relative
            path.write_text(script)
            path.chmod(0o755)
        (compiler / "keel_backend_libs.rsp").write_text("-lm\n")
        runtime = self.cache / "runtime" / status["keys"]["runtime_cache_key"]
        runtime.mkdir(parents=True)
        for unit in ("kova_rt", "kova_rt_sys", "kova_rt_compact",
                     "kova_crypto_rt", "kova_rt_obs_stub"):
            (runtime / f"{prefix}{unit}{library}").write_bytes(b"!<arch>\n")
        self.clear_log()
        result = self.cli("build", "--json")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.commands(), [], "seeded slots must not invoke cmake")
        summary = json.loads(result.stdout)
        self.assertTrue(summary["fast"])
        self.assertLess(summary["wall_ms"], 2500)


class StatusTests(Fixture):
    def test_status_rejects_invalid_lock(self):
        document = self.lock_document()
        document["schema_version"] = 2
        self.write("bootstrap.lock", json.dumps(document))
        result = self.cli("status", "--json")
        self.assertEqual(result.returncode, 1)
        self.assertIn("schema_version must be 1", result.stderr)

    def test_status_json_reports_misses_then_hits(self):
        result = self.cli("status", "--json")
        self.assertEqual(result.returncode, 0, result.stderr)
        document = json.loads(result.stdout)
        self.assertRegex(document["compiler_cache_key"], r"^[0-9a-f]{64}$")
        self.assertRegex(document["runtime_cache_key"], r"^[0-9a-f]{64}$")
        self.assertRegex(document["native_bridge_key"], r"^[0-9a-f]{64}$")
        self.assertEqual(document["stage0"]["version"], "v0.4.3")
        for name in ("stage0", "native_sdk", "compiler", "runtime"):
            self.assertEqual(document[name]["state"], "MISS")
        self.assertIn("compiler_cache_key", document["keys"])
        self.assertIn("runtime_cache_key", document["keys"])
        self.assertIn("native_bridge_key", document["keys"])
        self.assertEqual(document["global_cas"]["files"], 0)

    def test_native_key_tracks_bridge_and_abi_not_stage1(self):
        lock = kova_dev.load_lock(self.root)
        baseline = kova_dev.native_bridge_key(self.root, lock)
        self.write("compiler/compiler.kova", "package compiler\n// changed\n")
        self.assertEqual(baseline, kova_dev.native_bridge_key(self.root, lock))
        self.write("compiler/backend/llvm/bridge/llvm_bridge.cpp", "int bridge = 2;\n")
        self.assertNotEqual(baseline, kova_dev.native_bridge_key(self.root, lock))

    def test_native_key_includes_public_bridge_header(self):
        lock = kova_dev.load_lock(self.root)
        baseline = kova_dev.native_bridge_key(self.root, lock)
        self.write(
            "runtime/abi/include/kova/runtime/llvm_bridge.h",
            "#define KOVA_LLVM_BRIDGE_ABI_VERSION 1\n// public\n",
        )
        self.assertNotEqual(baseline, kova_dev.native_bridge_key(self.root, lock))

    def test_native_key_tracks_shared_relocator(self):
        lock = kova_dev.load_lock(self.root)
        path = "runtime/native/hotpatch_reloc_core.h"
        self.write(path, "/* shared relocator */\n")
        baseline = kova_dev.native_bridge_key(self.root, lock)
        self.write(path, "/* updated relocator */\n")
        self.assertNotEqual(baseline, kova_dev.native_bridge_key(self.root, lock))


class EnsureStage0Tests(Fixture):
    def test_build_population_and_warm_hit(self):
        self.stage0_archive()
        result = self.cli("build", "--json")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(self.commands()), 2, self.commands())
        summary = json.loads(result.stdout)
        self.assertTrue(summary["cmake"])
        self.assertEqual(summary["layers"]["compiler"], "MISS")
        status = json.loads(self.cli("status", "--json").stdout)
        for layer in ("stage0", "native_sdk", "compiler", "runtime"):
            self.assertEqual(status[layer]["state"], "HIT", layer)
        native = Path(status["native_sdk"]["path"])
        self.assertTrue((native / "manifest.json").is_file())
        self.assertTrue((native / "keel_backend_libs.rsp").is_file())
        self.assertTrue(list(native.rglob("libkova_llvm_bridge.a")))

        self.clear_log()
        result = self.cli("build", "--json")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.commands(), [], "warm build must not invoke cmake")
        summary = json.loads(result.stdout)
        self.assertTrue(summary["fast"])
        self.assertLess(summary["wall_ms"], 2500)
        build = self.root / "build" / kova_dev.host_preset()
        self.assertTrue((build / "stage1-bin/kova").is_file())
        self.assertTrue((build / "bootstrap-receipt.json").is_file())
        self.assertTrue((self.cache / "cas-stats.json").is_file())
        receipt = json.loads((build / "bootstrap-receipt.json").read_text())
        self.assertEqual(
            receipt["compiler_cache_key"],
            status["keys"]["compiler_cache_key"],
        )
        self.assertTrue(os.access(build / "kova", os.X_OK))

    def test_stage1_edit_keeps_other_keys_hit(self):
        self.stage0_archive()
        self.assertEqual(self.cli("build").returncode, 0)
        baseline = json.loads(self.cli("status", "--json").stdout)
        self.write("compiler/compiler.kova", "package compiler\n// compiler edit\n")
        self.clear_log()
        result = self.cli("build", "--json")
        self.assertEqual(result.returncode, 0, result.stderr)
        summary = json.loads(result.stdout)
        status = json.loads(self.cli("status", "--json").stdout)
        self.assertNotEqual(
            baseline["keys"]["compiler_cache_key"], status["keys"]["compiler_cache_key"]
        )
        self.assertEqual(
            baseline["keys"]["native_bridge_key"], status["keys"]["native_bridge_key"]
        )
        self.assertEqual(
            baseline["keys"]["runtime_cache_key"], status["keys"]["runtime_cache_key"]
        )
        self.assertEqual(baseline["native_sdk"]["state"], "HIT")
        self.assertEqual(baseline["runtime"]["state"], "HIT")
        # The edited compiler key starts as a miss, then the build repopulates it.
        self.assertEqual(summary["layers"]["compiler"], "MISS")
        self.assertEqual(summary["layers"]["native_sdk"], "HIT")
        self.assertEqual(summary["layers"]["runtime"], "HIT")
        self.assertEqual(status["compiler"]["state"], "HIT")
        self.assertEqual(status["native_sdk"]["state"], "HIT")
        self.assertEqual(status["runtime"]["state"], "HIT")
        command = " ".join(summary["command"])
        self.assertIn("-DKEEL_PREBUILT_LLVM_BRIDGE=", command)
        self.assertNotIn("-DKEEL_PREBUILT_LLVM_BRIDGE= ", command)
        bridge = [
            argument for argument in summary["command"]
            if argument.startswith("-DKEEL_PREBUILT_LLVM_BRIDGE=")
        ]
        self.assertTrue(bridge and bridge[0].split("=", 1)[1])

    def test_runtime_edit_keeps_compiler_hit(self):
        self.stage0_archive()
        self.assertEqual(self.cli("build").returncode, 0)
        baseline = json.loads(self.cli("status", "--json").stdout)
        self.write("runtime/native/runtime.c", "int runtime = 2;\n")
        before = json.loads(self.cli("status", "--json").stdout)
        self.clear_log()
        result = self.cli("build", "--json")
        self.assertEqual(result.returncode, 0, result.stderr)
        status = json.loads(self.cli("status", "--json").stdout)
        self.assertEqual(
            baseline["keys"]["compiler_cache_key"], status["keys"]["compiler_cache_key"]
        )
        self.assertNotEqual(
            baseline["keys"]["runtime_cache_key"], status["keys"]["runtime_cache_key"]
        )
        self.assertEqual(before["runtime"]["state"], "MISS")
        self.assertEqual(status["compiler"]["state"], "HIT")
        self.assertEqual(status["native_sdk"]["state"], "HIT")
        self.assertEqual(status["runtime"]["state"], "HIT")

    def test_no_cache_skips_restore_and_population(self):
        self.stage0_archive()
        self.assertEqual(self.cli("build").returncode, 0)
        status = json.loads(self.cli("status", "--json").stdout)
        self.clear_log()
        result = self.cli("build", "--json", "--no-cache")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(self.commands()), 2)
        summary = json.loads(result.stdout)
        self.assertFalse(summary["restored"])
        self.assertEqual(summary["populated"], {})
        after = json.loads(self.cli("status", "--json").stdout)
        self.assertEqual(after["keys"], status["keys"])

    def test_cold_seed_clears_prebuilt_options(self):
        result = self.cli("build", "--dry-run", "--json", "--cold-seed")
        self.assertEqual(result.returncode, 0, result.stderr)
        summary = json.loads(result.stdout)
        self.assertIn("-DKEEL_BOOTSTRAP_FROM_SEED=ON", summary["command"])
        for option in (
            "-DKOVA_PREBUILT_COMPILER=",
            "-DKEEL_PREBUILT_LLVM_BRIDGE=",
        ):
            self.assertIn(option, summary["command"])

    def test_cold_seed_builds_and_repopulates(self):
        self.stage0_archive()
        self.assertEqual(self.cli("build").returncode, 0)
        self.clear_log()
        result = self.cli("build", "--json", "--cold-seed")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(self.commands()), 2, self.commands())
        summary = json.loads(result.stdout)
        self.assertEqual(
            summary["layers"],
            {"stage0": "MISS", "native_sdk": "MISS", "compiler": "MISS", "runtime": "MISS"},
        )
        self.assertFalse(summary["restored"])

    def test_corrupt_compiler_slot_triggers_repair_build(self):
        self.stage0_archive()
        self.assertEqual(self.cli("build").returncode, 0)
        status = json.loads(self.cli("status", "--json").stdout)
        compiler_slot = Path(status["compiler"]["path"])
        (compiler_slot / "kova").write_text("# broken\n")
        self.clear_log()
        result = self.cli("build", "--json")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(self.commands()), 2, self.commands())
        summary = json.loads(result.stdout)
        self.assertIn("repair", summary)
        self.assertEqual(summary["layers"]["compiler"], "MISS")
        self.clear_log()
        result = self.cli("build", "--json")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.commands(), [], "repair must repopulate the slot")
        status = json.loads(self.cli("status", "--json").stdout)
        self.assertEqual(status["compiler"]["state"], "HIT")

    def test_offline_without_stage0_fails_cleanly(self):
        result = self.cli("build", "--offline")
        self.assertEqual(result.returncode, 1)
        self.assertIn("--offline", result.stderr)

    def test_dry_run_predicts_stage0_without_downloading(self):
        result = self.cli("build", "--dry-run", "--json")
        self.assertEqual(result.returncode, 0, result.stderr)
        summary = json.loads(result.stdout)
        self.assertFalse(summary["cmake"])
        options = [
            argument for argument in summary["command"]
            if argument.startswith("-DKOVA_PREBUILT_COMPILER=")
        ]
        self.assertEqual(len(options), 1)
        self.assertTrue(options[0].split("=", 1)[1])
        self.assertFalse((self.cache / "stage0").exists())

    def test_global_cache_and_ccache_export(self):
        self.stage0_archive()
        result = self.cli("build", "--json")
        self.assertEqual(result.returncode, 0, result.stderr)
        summary = json.loads(result.stdout)
        self.assertIn(str(self.cache / "cas"), summary["global_cache_dir"])
        for name in ("sccache", "ccache"):
            self.write_bin(name, "#!" + sys.executable + "\npass\n")
        self.clear_log()
        result = self.cli("build", "--json", "--no-cache")
        self.assertEqual(result.returncode, 0, result.stderr)
        summary = json.loads(result.stdout)
        launcher = any(
            "CMAKE_C_COMPILER_LAUNCHER=" in argument
            and str(self.bin) in argument
            for argument in summary["command"]
        )
        self.assertTrue(launcher, summary["command"])


class TestCommandTests(Fixture):
    def test_parallel_ctest_and_kova_discovery(self):
        self.stage0_archive()
        result = self.cli("test", "--parallel", "3", "--timeout", "42")
        self.assertEqual(result.returncode, 0, result.stderr)
        commands = self.commands()
        ctest = [line for line in commands if line.startswith("ctest")]
        self.assertEqual(len(ctest), 1)
        self.assertIn("--parallel 3", ctest[0])
        self.assertIn("--timeout 42", ctest[0])
        kova = [line for line in commands if line.startswith("discover ")]
        self.assertEqual(len(kova), 1)
        self.assertIn("--parallel 3", kova[0])
        self.assertIn(str(self.cache / "cas"), kova[0])

    def test_filter_reaches_kova_discovery(self):
        self.stage0_archive()
        result = self.cli(
            "test", "--suite", "kova", "--parallel", "2",
            "--filter", "tests/std_*/*.kova",
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        kova = [
            line for line in self.commands() if line.startswith("discover ")
        ]
        self.assertEqual(len(kova), 1)
        self.assertIn("--filter tests/std_*/*.kova", kova[0])

    def test_no_build_skips_cache_restore(self):
        result = self.cli("test", "--no-build", "--suite", "ctest")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(self.commands()), 1)


class MergedHookTests(Fixture):
    def setUp(self) -> None:
        super().setUp()
        self.write("cmake/kova_cache.cmake", """\
set(KEEL_PREBUILT_RUNTIME_DIR "" CACHE PATH "runtime")
set(KEEL_PREBUILT_STAGE1_COMPILER "" CACHE FILEPATH "stage1")
""")
        git(self.root, "add", "cmake/kova_cache.cmake")
        git(self.root, "commit", "-q", "-m", "cache hooks")

    def test_partial_stage1_build_uses_stage0_and_cached_native_runtime(self):
        self.stage0_archive()
        self.assertEqual(self.cli("build").returncode, 0)
        self.write("compiler/compiler.kova", "package compiler\n// edit\n")
        self.clear_log()
        result = self.cli("build", "--json")
        self.assertEqual(result.returncode, 0, result.stderr)
        summary = json.loads(result.stdout)
        self.assertEqual(summary["layers"]["compiler"], "MISS")
        self.assertEqual(summary["layers"]["native_sdk"], "HIT")
        self.assertEqual(summary["layers"]["runtime"], "HIT")
        options = {
            argument.split("=", 1)[0]: argument.split("=", 1)[1]
            for argument in summary["command"]
            if argument.startswith(("-DKEEL_", "-DKOVA_"))
        }
        self.assertTrue(options["-DKOVA_PREBUILT_COMPILER"])
        self.assertNotIn("stage1-bin", options["-DKOVA_PREBUILT_COMPILER"])
        self.assertTrue(options["-DKEEL_PREBUILT_LLVM_BRIDGE"])
        self.assertTrue(options["-DKEEL_PREBUILT_RUNTIME_DIR"])
        self.assertEqual(options["-DKEEL_PREBUILT_STAGE1_COMPILER"], "")

    def test_partial_runtime_build_reuses_cached_stage1(self):
        self.stage0_archive()
        self.assertEqual(self.cli("build").returncode, 0)
        self.write("runtime/native/runtime.c", "int runtime = 2;\n")
        self.clear_log()
        result = self.cli("build", "--json")
        self.assertEqual(result.returncode, 0, result.stderr)
        summary = json.loads(result.stdout)
        self.assertEqual(summary["layers"]["compiler"], "HIT")
        self.assertEqual(summary["layers"]["runtime"], "MISS")
        options = {
            argument.split("=", 1)[0]: argument.split("=", 1)[1]
            for argument in summary["command"]
            if argument.startswith(("-DKEEL_", "-DKOVA_"))
        }
        cached = Path(options["-DKEEL_PREBUILT_STAGE1_COMPILER"])
        self.assertTrue(cached.is_file())
        self.assertIn("compiler", cached.as_posix())
        self.assertEqual(options["-DKOVA_PREBUILT_COMPILER"], "")
        self.assertEqual(options["-DKEEL_PREBUILT_RUNTIME_DIR"], "")
        self.assertTrue(options["-DKEEL_PREBUILT_LLVM_BRIDGE"])

    def test_cold_seed_clears_merged_hook_options(self):
        result = self.cli("build", "--dry-run", "--json", "--cold-seed")
        self.assertEqual(result.returncode, 0, result.stderr)
        summary = json.loads(result.stdout)
        for option in (
            "-DKOVA_PREBUILT_COMPILER=",
            "-DKEEL_PREBUILT_STAGE1_COMPILER=",
            "-DKEEL_PREBUILT_LLVM_BRIDGE=",
            "-DKEEL_PREBUILT_RUNTIME_DIR=",
        ):
            self.assertIn(option, summary["command"])

    def test_configure_forces_cmake_on_full_hit(self):
        self.stage0_archive()
        self.assertEqual(self.cli("build").returncode, 0)
        self.clear_log()
        result = self.cli("build", "--configure", "--json")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(self.commands()), 2, self.commands())
        summary = json.loads(result.stdout)
        self.assertFalse(summary.get("fast", False))

    def test_force_forces_cmake_on_full_hit(self):
        self.stage0_archive()
        self.assertEqual(self.cli("build").returncode, 0)
        self.clear_log()
        result = self.cli("build", "--force", "--json")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(self.commands()), 2, self.commands())
        self.assertFalse(json.loads(result.stdout).get("fast", False))

    def test_ensure_ctest_configured_when_missing(self):
        self.stage0_archive()
        self.assertEqual(self.cli("build").returncode, 0)
        build = self.root / "build" / kova_dev.host_preset()
        (build / "CTestTestfile.cmake").unlink()
        self.clear_log()
        result = self.cli("build", "--ensure-ctest", "--json")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(self.commands()), 2, self.commands())
        self.assertTrue((build / "CTestTestfile.cmake").is_file())


class StatusDetailTests(Fixture):
    def test_cas_size_and_preset_selection(self):
        (self.cache / "cas").mkdir(parents=True)
        (self.cache / "cas" / "entry").write_bytes(b"cas bytes")
        result = self.cli("status", "--json", "--preset", kova_dev.host_preset())
        self.assertEqual(result.returncode, 0, result.stderr)
        document = json.loads(result.stdout)
        self.assertEqual(document["global_cas"]["bytes"], 9)
        self.assertEqual(document["global_cas"]["files"], 1)
        self.assertEqual(document["global_cas"]["state"], "HIT")
        self.assertTrue(document["build_dir"].endswith(kova_dev.host_preset()))

    def test_receipt_reports_match_after_population(self):
        archive = self.stage0_archive()
        self.assertIsNotNone(archive)
        self.assertEqual(self.cli("build").returncode, 0)
        document = json.loads(self.cli("status", "--json").stdout)
        self.assertTrue(document["receipt"]["matches"])


class CleanTests(Fixture):
    def test_prune_oldest_slots(self):
        keys = [f"{index:064x}" for index in range(1, 6)]
        for index, key in enumerate(keys):
            kova_dev.publish_slot(
                self.cache, "compiler", key,
                [(self.write(f"artifact-{index}.kova", "artifact"), "kova")],
            )
            metadata = self.cache / "compiler" / key / kova_dev.METADATA
            document = json.loads(metadata.read_text())
            document["created"] = index
            metadata.write_text(json.dumps(document))
        result = subprocess.run(
            [sys.executable, "-B", str(SCRIPT), "clean", "--keep", "3",
             "--cache-dir", str(self.cache)],
            cwd=self.root, env=self.environment(),
            text=True, capture_output=True, check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        removed = json.loads(result.stdout)
        self.assertEqual(sorted(removed["compiler"]), sorted(keys[:2]))
        remaining = sorted(
            path.name for path in (self.cache / "compiler").iterdir()
            if not path.name.startswith(".")
        )
        self.assertEqual(remaining, sorted(keys[2:]))

    def test_clean_all_removes_the_dev_cache(self):
        (self.cache / "compiler").mkdir(parents=True)
        (self.cache / "compiler" / "stale").write_text("x")
        result = subprocess.run(
            [sys.executable, "-B", str(SCRIPT), "clean", "--all",
             "--cache-dir", str(self.cache)],
            cwd=self.root, env=self.environment(), text=True,
            capture_output=True, check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(self.cache.exists())


class CacheGcTests(Fixture):
    def seed_cas(self) -> dict[str, Path]:
        cas = self.cache / "cas"
        entries = {}
        for index, age in enumerate((10, 20, 30, 40, 50)):
            key = f"{index + 1:064x}"
            blob = cas / "cas" / key[:2] / key
            blob.parent.mkdir(parents=True, exist_ok=True)
            blob.write_bytes(b"x" * (1024 * 1024))
            access = 1_000_000 + age
            os.utime(blob, (access, access))
            action = cas / "ac" / key[:2] / key
            action.parent.mkdir(parents=True, exist_ok=True)
            action.write_text(f"keel.action.v2\n-\t-\n{key}\tartifact\t1048576\n", encoding="utf-8")
            entries[key] = blob
        return entries

    def hold_lock(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        handle = path.open("w+b")
        if fcntl is not None:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        return handle

    def release_lock(self, handle) -> None:
        if fcntl is not None:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        handle.close()

    @unittest.skipIf(fcntl is None, "requires POSIX advisory locks")
    def test_status_json_reports_five_categories_and_active_leases(self):
        entries = self.seed_cas()
        cas = self.cache / "cas"
        lock = cas / "locks" / next(iter(entries))[:2] / f"{next(iter(entries))}.lock"
        lock.parent.mkdir(parents=True, exist_ok=True)
        handle = self.hold_lock(lock)
        try:
            result = self.cli("status", "--json")
            self.assertEqual(result.returncode, 0, result.stderr)
            document = json.loads(result.stdout)
            quota = document["global_cas"]["quota"]
            self.assertEqual(quota["active_lease_count"], 1)
            self.assertGreaterEqual(quota["physical_dedup_bytes"], 5 * 1024 * 1024)
            self.assertEqual(
                {row["category"] for row in quota["categories"]},
                {
                    "shared_persistent", "index_journal", "scratch",
                    "prefetch_unpack", "runtime_old_code", "toolchain_pin",
                },
            )
        finally:
            self.release_lock(handle)

    def test_status_reports_all_five_categories_and_toolchain_pin(self):
        cas = self.cache / "cas"
        for relative, size in (
            ("cas/" + "a" * 2 + "/" + "a" * 64, 100),
            ("ac/" + "b" * 2 + "/" + "b" * 64, 200),
            ("scratch/unpack.tmp", 300),
            ("bridge-workers/worker-x.tmp", 400),
            ("rt/" + "c" * 2 + "/" + "c" * 64, 500),
            ("ac/" + "d" * 2 + "/" + "d" * 64, 600),
        ):
            path = cas / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"z" * size)
        result = self.cli("status", "--json")
        self.assertEqual(result.returncode, 0, result.stderr)
        quota = json.loads(result.stdout)["global_cas"]["quota"]
        categories = {row["category"] for row in quota["categories"]}
        self.assertTrue({
            "shared_persistent", "index_journal", "scratch",
            "prefetch_unpack", "runtime_old_code", "toolchain_pin",
        }.issubset(categories))
        self.assertEqual(quota["active_lease_count"], 0)

    def test_status_reports_all_five_categories_on_empty_cache(self):
        result = self.cli("status", "--json")
        self.assertEqual(result.returncode, 0, result.stderr)
        quota = json.loads(result.stdout)["global_cas"]["quota"]
        self.assertEqual(
            {row["category"] for row in quota["categories"]},
            {
                "shared_persistent", "index_journal", "scratch",
                "prefetch_unpack", "runtime_old_code", "toolchain_pin",
            },
        )
        self.assertFalse(quota["prefetch_halted"])

    @unittest.skipIf(fcntl is None, "requires POSIX advisory locks")
    def test_shared_blob_referenced_by_two_actions_is_not_evicted(self):
        cas = self.cache / "cas"
        blob_key = "1" * 64
        blob = cas / "cas" / blob_key[:2] / blob_key
        blob.parent.mkdir(parents=True, exist_ok=True)
        blob.write_bytes(b"x" * (1024 * 1024))
        os.utime(blob, (1, 1))
        actions = []
        for index, key in enumerate(("2" * 64, "3" * 64)):
            access = 1_000_000 + index
            action = cas / "ac" / key[:2] / key
            action.parent.mkdir(parents=True, exist_ok=True)
            action.write_text(
                f"keel.action.v2\n-\t-\n{blob_key}\tartifact\t1048576\n", encoding="utf-8"
            )
            os.utime(action, (access, access))
            actions.append(action)
        held = actions[1]
        lock = cas / "locks" / held.parent.name / f"{held.name}.lock"
        handle = self.hold_lock(lock)
        try:
            result = self.cli("cache-gc", "--max-mib", "1", "--json")
            self.assertEqual(result.returncode, 0, result.stderr)
            document = json.loads(result.stdout)
            self.assertTrue(blob.exists(), "a shared leaf survives while its root is retained")
            self.assertTrue(held.exists(), "the leased root is retained")
            self.assertEqual(document["status"], "budget_exceeded_pinned")
        finally:
            self.release_lock(handle)

    def test_shared_blob_lives_until_its_last_root_is_evicted(self):
        cas = self.cache / "cas"
        blob_key = "1" * 64
        blob = cas / "cas" / blob_key[:2] / blob_key
        blob.parent.mkdir(parents=True, exist_ok=True)
        blob.write_bytes(b"x" * (1024 * 1024))
        os.utime(blob, (1, 1))
        for index, key in enumerate(("2" * 64, "3" * 64)):
            access = 1_000_000 + index
            action = cas / "ac" / key[:2] / key
            action.parent.mkdir(parents=True, exist_ok=True)
            action.write_text(
                f"keel.action.v2\n-\t-\n{blob_key}\tartifact\t1048576\n", encoding="utf-8"
            )
            os.utime(action, (access, access))
        unique_key = "4" * 64
        unique_blob = cas / "cas" / unique_key[:2] / unique_key
        unique_blob.parent.mkdir(parents=True, exist_ok=True)
        unique_blob.write_bytes(b"y" * (2 * 1024 * 1024))
        os.utime(unique_blob, (1, 1))
        unique_action = cas / "ac" / unique_key[:2] / unique_key
        unique_action.parent.mkdir(parents=True, exist_ok=True)
        unique_action.write_text(
            f"keel.action.v2\n-\t-\n{unique_key}\tartifact\t2097152\n", encoding="utf-8"
        )
        os.utime(unique_action, (1, 1))

        result = self.cli("cache-gc", "--max-mib", "2", "--json")
        self.assertEqual(result.returncode, 0, result.stderr)
        document = json.loads(result.stdout)
        self.assertLessEqual(document["bytes_after"], document["budget_bytes"])
        self.assertTrue(blob.exists(), "shared payload survives while a root is retained")

        # Full sweep to zero must leave no action root pointing at a missing payload.
        result = self.cli("cache-gc", "--max-mib", "1", "--json")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(blob.exists(), "shared payload is reclaimed after its last root")
        for action in (cas / "ac").glob("*/*"):
            for digest in kova_dev._read_action_references(action):
                self.assertTrue((cas / "cas" / digest[:2] / digest).exists())

    def test_live_gc_removes_old_actions_without_dangling_references(self):
        entries = self.seed_cas()
        cas = self.cache / "cas"
        result = self.cli("cache-gc", "--max-mib", "3", "--json")
        self.assertEqual(result.returncode, 0, result.stderr)
        document = json.loads(result.stdout)
        self.assertLessEqual(document["bytes_after"], document["budget_bytes"])

        actions = sorted((cas / "ac").glob("*/*"))
        self.assertLess(len(actions), len(entries), "old action roots are reclaimed, not just blobs")
        for action in actions:
            references = kova_dev._read_action_references(action)
            for digest in references:
                if digest in entries.keys() or (cas / "cas" / digest[:2] / digest).exists():
                    self.assertTrue(
                        (cas / "cas" / digest[:2] / digest).exists(),
                        f"retained action {action.name} references evicted blob {digest}",
                    )

    @unittest.skipIf(fcntl is None, "requires POSIX advisory locks")
    def test_live_gc_removes_old_actions_without_dangling_lease_references(self):
        entries = self.seed_cas()
        cas = self.cache / "cas"
        held_key = list(entries)[0]
        lock = cas / "locks" / held_key[:2] / f"{held_key}.lock"
        handle = self.hold_lock(lock)
        try:
            result = self.cli("cache-gc", "--max-mib", "3", "--json")
            self.assertEqual(result.returncode, 0, result.stderr)
            action = cas / "ac" / held_key[:2] / held_key
            self.assertTrue(action.exists(), "leased action roots stay with their blob")
            self.assertTrue(entries[held_key].exists())
            references = kova_dev._read_action_references(action)
            for digest in references:
                self.assertTrue(
                    (cas / "cas" / digest[:2] / digest).exists(),
                    f"leased action references evicted blob {digest}",
                )
        finally:
            self.release_lock(handle)

    def test_cache_gc_recovers_stale_lock_and_crashed_leader_temp(self):
        cas = self.cache / "cas"
        lock = cas / "locks" / ("e" * 2) / ("e" * 64 + ".lock")
        lock.parent.mkdir(parents=True, exist_ok=True)
        lock.write_text("stale", encoding="utf-8")
        os.utime(lock, (1, 1))
        stale = cas / "bridge-workers" / ("worker-" + "f" * 16 + ".tmp")
        stale.parent.mkdir(parents=True, exist_ok=True)
        stale.write_bytes(b"half-written")
        result = self.cli("cache-gc", "--json")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(lock.exists(), "crashed lock is recovered")
        self.assertFalse(stale.exists(), "stale temp is recovered")
        document = json.loads(result.stdout)
        self.assertGreater(document["recovered_temp_bytes"], 0)

    def test_cache_gc_dry_run_does_not_mutate_and_live_prune_evicts_oldest(self):
        entries = self.seed_cas()
        result = self.cli("cache-gc", "--max-mib", "5", "--dry-run", "--json")
        self.assertEqual(result.returncode, 0, result.stderr)
        document = json.loads(result.stdout)
        self.assertEqual(document["status"], "dry_run")
        self.assertGreater(document["would_evict"], 0)
        self.assertTrue(all(path.exists() for path in entries.values()))

        result = self.cli("cache-gc", "--max-mib", "5", "--json")
        self.assertEqual(result.returncode, 0, result.stderr)
        document = json.loads(result.stdout)
        self.assertGreater(document["removed_bytes"], 0)
        self.assertLessEqual(document["bytes_after"], document["budget_bytes"])
        remaining_blobs = {
            path.name for path in (self.cache / "cas" / "cas").glob("*/*")
            if path.is_file()
        }
        self.assertTrue(remaining_blobs, "newest roots survive")
        for action in (self.cache / "cas" / "ac").glob("*/*"):
            for digest in kova_dev._read_action_references(action):
                self.assertIn(digest, remaining_blobs)

    def test_frontend_entry_root_evicts_with_its_kir_payload(self):
        cas = self.cache / "cas"
        kir_key = "a" * 64
        entry_key = "b" * 64
        kir = cas / "frontend-v1" / "kir" / kir_key[:2] / f"{kir_key}.kir"
        kir.parent.mkdir(parents=True, exist_ok=True)
        kir.write_bytes(b"k" * (1024 * 1024))
        os.utime(kir, (1, 1))
        entry = cas / "frontend-v1" / "entries" / entry_key[:2] / f"{entry_key}.json"
        entry.parent.mkdir(parents=True, exist_ok=True)
        entry.write_text(
            json.dumps({"format": "keel.frontend.v1", "key": entry_key, "kir": kir_key}),
            encoding="utf-8",
        )
        os.utime(entry, (1, 1))
        result = self.cli("cache-gc", "--max-mib", "1", "--json")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(entry.exists(), "frontend entry is an evictable action root")
        self.assertFalse(kir.exists(), "frontend KIR leaves with its entry root")

    def test_runtime_kir_manifest_evicts_with_its_cgu_payload(self):
        cas = self.cache / "cas"
        cgu_key = "c" * 64
        cgu = cas / "cas" / cgu_key[:2] / f"cgu-{cgu_key}.o"
        cgu.parent.mkdir(parents=True, exist_ok=True)
        cgu.write_bytes(b"o" * (1024 * 1024))
        os.utime(cgu, (1, 1))
        kir_key = "d" * 64
        manifest = cas / "cas" / kir_key[:2] / f"kir-{kir_key}.cgu"
        manifest.parent.mkdir(parents=True, exist_ok=True)
        manifest.write_text(f"{'0' * 64}\n{cgu_key}\n", encoding="utf-8")
        os.utime(manifest, (1, 1))
        result = self.cli("cache-gc", "--max-mib", "1", "--json")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(manifest.exists(), "KIR manifest is an evictable runtime root")
        self.assertFalse(cgu.exists(), "CGU payload leaves with its KIR manifest")

    def test_frontend_manifest_evicts_with_its_bmeta_payloads(self):
        cas = self.cache / "cas"
        bmeta_key = "e" * 64
        bmeta = cas / "frontend-v1" / "bmeta" / bmeta_key[:2] / f"{bmeta_key}.bmeta"
        bmeta.parent.mkdir(parents=True, exist_ok=True)
        bmeta.write_bytes(b"b" * (1024 * 1024))
        os.utime(bmeta, (1, 1))
        entry_key = "f" * 64
        entry = cas / "frontend-v1" / "entries" / entry_key[:2] / f"{entry_key}.json"
        entry.parent.mkdir(parents=True, exist_ok=True)
        entry.write_text(
            json.dumps({"format": "keel.frontend.v1", "key": entry_key, "bmeta": bmeta_key}),
            encoding="utf-8",
        )
        os.utime(entry, (1, 1))
        result = self.cli("cache-gc", "--max-mib", "1", "--json")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(entry.exists())
        self.assertFalse(bmeta.exists(), "frontend bmeta leaves with its entry root")

    def test_link_action_root_evicts_with_its_binary_blob(self):
        cas = self.cache / "cas"
        binary_key = "1" * 64
        binary = cas / "cas" / binary_key[:2] / binary_key
        binary.parent.mkdir(parents=True, exist_ok=True)
        binary.write_bytes(b"e" * (1024 * 1024))
        os.utime(binary, (1, 1))
        seed = "2" * 64
        slot = cas / "link-actions-v2" / seed[:2] / seed
        slot.parent.mkdir(parents=True, exist_ok=True)
        slot.write_text(
            json.dumps({"key": "3" * 64, "binary": binary_key, "files": [], "missing": []}),
            encoding="utf-8",
        )
        os.utime(slot, (1, 1))
        result = self.cli("cache-gc", "--max-mib", "1", "--json")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(slot.exists(), "closed link action is an evictable root")
        self.assertFalse(binary.exists(), "linked binary leaves with its link action")

    @unittest.skipIf(fcntl is None, "requires POSIX advisory locks")
    def test_hotpatch_baseline_and_object_follow_the_output_lease(self):
        cas = self.cache / "cas"
        digest = "1" * 64
        blob = cas / "cas" / digest[:2] / digest
        blob.parent.mkdir(parents=True, exist_ok=True)
        blob.write_bytes(b"o" * (1024 * 1024))
        key = "2" * 64
        baseline = cas / "macho-hotpatch-v1" / key[:2] / key
        baseline.parent.mkdir(parents=True, exist_ok=True)
        baseline.write_text(json.dumps({"object": digest}), encoding="utf-8")
        handle = self.hold_lock(cas / "locks" / key[:2] / f"{key}.lock")
        try:
            result = self.cli("cache-gc", "--max-mib", "1", "--json")
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(json.loads(result.stdout)["status"], "budget_exceeded_pinned")
            self.assertTrue(baseline.exists())
            self.assertTrue(blob.exists())
        finally:
            self.release_lock(handle)
        result = self.cli("cache-gc", "--max-mib", "1", "--json")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["status"], "ok")
        self.assertFalse(baseline.exists())
        self.assertFalse(blob.exists())

    @unittest.skipIf(fcntl is None, "requires POSIX advisory locks")
    def test_cache_gc_preserves_active_lease_even_below_budget(self):
        entries = self.seed_cas()
        held = next(iter(entries.values()))
        lock = self.cache / "cas" / "locks" / held.parent.name / f"{held.name}.lock"
        lock.parent.mkdir(parents=True, exist_ok=True)
        handle = self.hold_lock(lock)
        try:
            result = self.cli("cache-gc", "--max-mib", "1", "--json")
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertTrue(held.exists(), "active worktree lease must not be evicted")
            document = json.loads(result.stdout)
            self.assertEqual(document["active_lease_count"], 1)
        finally:
            self.release_lock(handle)

    @unittest.skipIf(fcntl is None, "requires POSIX advisory locks")
    def test_concurrent_worktree_leases_keep_independent_action_roots(self):
        entries = self.seed_cas()
        first, second = list(entries.values())[:2]
        handles = []
        for blob in (first, second):
            handle = self.hold_lock(
                self.cache / "cas" / "locks" / blob.parent.name / f"{blob.name}.lock"
            )
            handles.append(handle)
        try:
            result = self.cli("cache-gc", "--max-mib", "1", "--json")
            self.assertEqual(result.returncode, 0, result.stderr)
            document = json.loads(result.stdout)
            self.assertEqual(document["active_lease_count"], 2)
            self.assertTrue(first.exists())
            self.assertTrue(second.exists())
            self.assertGreater(document["removed_bytes"], 0)
        finally:
            for handle in handles:
                self.release_lock(handle)


if __name__ == "__main__":
    unittest.main()
