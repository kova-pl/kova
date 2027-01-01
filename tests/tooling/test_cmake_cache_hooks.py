"""Exercise the cache options through the project's CMake and CTest entry points."""

import json
import os
from pathlib import Path
import platform
import re
import shutil
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]
PLATFORMS = {"Linux": "linux-x64", "Darwin": "macos-arm64", "Windows": "windows-x64"}
RUNTIME_ARCHIVES = (
    "kova_rt",
    "kova_rt_sys",
    "kova_rt_compact",
    "kova_crypto_rt",
    "kova_rt_obs_stub",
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
if arguments[:1] == ["check"] and "--emit-sema-json" in arguments:
    sys.stdout.write('{"symbols":[]}\\n')
    sys.exit(0)
if arguments[:1] != ["build"]:
    sys.stderr.write(f"fake kova: unsupported invocation: {arguments}\\n")
    sys.exit(2)
try:
    output = Path(arguments[arguments.index("-o") + 1])
except (ValueError, IndexError):
    sys.stderr.write("fake kova: --emit-obj requires -o <path>\\n")
    sys.exit(2)
compiler = os.environ.get("CC") or shutil.which("cc")
if "--emit-obj" in arguments and compiler is None:
    sys.stderr.write("fake kova: host C compiler not found\\n")
    sys.exit(2)
output.parent.mkdir(parents=True, exist_ok=True)
if "--emit-obj" in arguments:
    with tempfile.TemporaryDirectory() as directory:
        source = Path(directory) / "fake_kova.c"
        symbol = "".join(
            character if character.isalnum() else "_" for character in output.stem
        )
        source.write_text(f"int fake_kova_{symbol};\\n", encoding="utf-8")
        subprocess.run([compiler, "-c", str(source), "-o", str(output)], check=True)
else:
    shutil.copy2(Path(sys.argv[0]), output)
    output.chmod(0o755)
    Path(str(output) + ".kova_sym").write_text("", encoding="utf-8")
if "--emit-depfile" in arguments:
    depfile = Path(arguments[arguments.index("--emit-depfile") + 1])
    depfile.parent.mkdir(parents=True, exist_ok=True)

    def escape_path(path):
        return "".join(
            "\\\\" + character if character in " \\t#:\\\\" else
            "$$" if character == "$" else character
            for character in path.as_posix()
        )

    depfile.write_text(
        f"{escape_path(output)}: {escape_path(Path(arguments[1]))}\\n",
        encoding="utf-8",
    )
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
        # CMake invokes the cached compiler as an executable on Windows.
        if os.name == "nt":
            return self.build_cached_compiler_fixture()
        compiler = directory / "compiler"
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

    def test_windows_runtime_and_seed_link_system_libraries(self):
        runtime_cmake = (ROOT / "cmake/KovaRuntimeTargets.cmake").read_text(encoding="utf-8")
        bootstrap_cmake = (ROOT / "cmake/KovaBootstrapSources.cmake").read_text(encoding="utf-8")
        runtime = re.search(
            r"if\(WIN32\)\n    set\(_keel_rt_system_libraries ([^)]*)\)", runtime_cmake
        )
        self.assertIsNotNone(runtime)
        for library in ("ws2_32", "bcrypt", "synchronization", "advapi32", "crypt32", "user32"):
            self.assertIn(library, runtime.group(1).split())

        seed = re.search(
            r'set\(_keel_seed_link_before ""\).*?'
            r"    elseif\(WIN32\)(.*?)\n    else\(\)",
            bootstrap_cmake,
            re.DOTALL,
        )
        self.assertIsNotNone(seed)
        seed_libraries = re.search(
            r"list\(APPEND _keel_seed_link_after(.*?)\)", seed.group(1), re.DOTALL
        )
        self.assertIsNotNone(seed_libraries)
        entries = seed_libraries.group(1).split()
        for library in (
            "ws2_32.lib", "bcrypt.lib", "synchronization.lib",
            "advapi32.lib", "crypt32.lib", "user32.lib",
        ):
            self.assertIn(library, entries)

        runtime_branch = runtime_cmake.index("if(KEEL_PREBUILT_RUNTIME_DIR)")
        runtime_branch_end = runtime_cmake.index("\nendif()\n\nif(WIN32)", runtime_branch)
        shared_windows_links = runtime_cmake.index("set(_keel_rt_system_libraries", runtime_branch_end)
        self.assertGreater(shared_windows_links, runtime_branch_end)
        self.assertIn(
            "target_link_libraries(kova_crypto_rt INTERFACE crypt32 user32 advapi32)",
            runtime_cmake[shared_windows_links:],
        )
        self.assertIn(
            "target_link_libraries(kova_rt_obs_stub ${_keel_runtime_link_scope} advapi32)",
            runtime_cmake[shared_windows_links:],
        )
        uds = runtime_cmake.index("target_link_libraries(kova_rt_obs_uds PUBLIC advapi32)")
        self.assertGreater(uds, runtime_branch_end)

    def test_runtime_cache_rejects_missing_directory_and_archive(self):
        cache = self.work / "runtime"
        option = f"-DKEEL_PREBUILT_RUNTIME_DIR={cache}"
        build = self.work / "build"
        result = self.configure(build, option, succeeds=False)
        self.assertIn("KEEL_PREBUILT_RUNTIME_DIR is not a directory", result.stderr)

        cache.mkdir()
        (cache / "libkova_rt.a").write_bytes(b"!<arch>\n")
        result = self.configure(build, option, succeeds=False)
        self.assertRegex(result.stderr, r"KEEL_PREBUILT_RUNTIME_DIR is missing (lib)?kova_rt_sys\.(a|lib)")

    def test_default_and_stage1_only_register_same_tests(self):
        default = self.work / "default"
        self.configure(default)
        tests = self.registered_tests(default)
        self.assertIn("kova_bootstrap_dependencies", tests)
        self.assertIn("kova_ed25519_tests", tests)
        self.assertIn("kova_llvm_bridge_worker_cache", tests)
        self.assertIn("kova_rt_wasm_json_tests", tests)

        compiler = self.fake_compiler(self.work)
        suffix = ".exe" if os.name == "nt" else ""
        for split_objects in ("ON", "OFF"):
            with self.subTest(split_objects=split_objects):
                cached = self.work / split_objects
                self.configure(
                    cached,
                    f"-DKEEL_PREBUILT_STAGE1_COMPILER={compiler}",
                    f"-DKEEL_BOOTSTRAP_SEED={self.work / 'missing-seed.bc'}",
                    f"-DKEEL_CACHE_STAGE1_OBJECTS={split_objects}",
                )
                self.assertEqual(self.registered_tests(cached), tests)
                stage1 = self.command(
                    "ninja", "-C", cached, "-t", "commands", f"stage1-bin/kova{suffix}",
                ).stdout
                self.assertRegex(stage1, r"-E copy .*stage1-bin[/\\]kova")
                self.assertNotIn("compiler/kova_s1.kova", stage1)
                self.assertNotIn("--link-object", stage1)
                public = self.command("ninja", "-C", cached, "-t", "commands", "kova").stdout
                self.assertIn("gen_backend_rsp.py", public)
                self.assertIn("runtime/native/keel_rt.c", public.replace("\\", "/"))
                self.assertIn("libkova_rt_core.a", public)
                self.assertNotIn("--link-object", public)

    def test_runtime_depfiles_require_a_writable_compiler(self):
        objects = ["obs_c_abi_exports", "mem_c_abi_exports"]
        if platform.system() == "Linux":
            objects.extend(["obs_flight_recorder", "obs_flight_watchdog"])
        extension = "obj" if os.name == "nt" else "o"
        compiler = self.fake_compiler(self.work)
        for mode, option in (
            ("seed", "-DKEEL_BOOTSTRAP_FROM_SEED=ON"),
            ("prebuilt", f"-DKOVA_PREBUILT_COMPILER={compiler}"),
            ("cached", f"-DKEEL_PREBUILT_STAGE1_COMPILER={compiler}"),
        ):
            build = self.work / mode
            self.configure(build, option, "-DKOVA_USE_EXACT_DEPFILE=ON")
            for name in objects:
                with self.subTest(mode=mode, name=name):
                    target = f"kova_rt/{name}.{extension}"
                    commands = self.command("ninja", "-C", build, "-t", "commands", target)
                    compile_line = commands.stdout.splitlines()[-1]
                    self.assertEqual("--emit-depfile" in compile_line, mode == "cached")
                    self.assertEqual("rewrite_kova_depfile.py" in compile_line, mode == "cached")
                    if mode != "cached":
                        query = self.command("ninja", "-C", build, "-t", "query", target)
                        self.assertIn("runtime/atomic.kova", query.stdout.replace("\\", "/"))

    def test_prebuilt_stage0_leaves_runtime_exports_to_stage1(self):
        build = self.work / "prebuilt"
        self.configure(build, f"-DKOVA_PREBUILT_COMPILER={self.fake_compiler(self.work)}",
                       "-DKEEL_CACHE_STAGE1_OBJECTS=ON")
        commands = self.command("ninja", "-C", build, "-t", "commands", "kova_rt_core")
        lines = commands.stdout.replace("\\", "/").splitlines()
        for source in ("os/c_abi_exports", "debug/c_abi_exports", "host/os_c_abi_exports",
                       "fs/c_abi_exports", "host/cache_c_abi_exports"):
            with self.subTest(source=source):
                builds = [line for line in lines if f"runtime/{source}.kova" in line and "--emit-obj" in line]
                self.assertEqual(len(builds), 1)
                self.assertIn("stage1-bin/kova-bootstrap", builds[0])
                self.assertIn(f"KEEL_SOURCE_ROOT={ROOT.as_posix()}", builds[0])

    def test_stage1_runtime_core_link_dependencies(self):
        suffix = ".exe" if os.name == "nt" else ""
        archive = "libkova_rt_core.a"
        seed_context = "keel_seed_context_compat"
        seed_rt_core = "keel_seed_rt_core_compat"
        stage1_target = f"stage1-bin/kova{suffix}"
        bootstrap_target = f"stage1-bin/kova-bootstrap{suffix}"
        for cache_objects in ("ON", "OFF"):
            with self.subTest(cache_objects=cache_objects):
                build = self.work / cache_objects
                self.configure(build, f"-DKEEL_CACHE_STAGE1_OBJECTS={cache_objects}")
                self.command(
                    sys.executable, ROOT / "scripts/gen_backend_rsp.py", build,
                    os.environ.get("CC", "cc"), "--msvc-runtime=MultiThreaded",
                )
                rsp = (build / "keel_backend_libs.rsp").read_text(encoding="utf-8")
                self.assertRegex(rsp.replace("\\", "/"), r"/libkova_rt\.a|kova_rt\.lib")
                self.assertNotIn(archive, rsp)
                self.assertNotIn(seed_context, rsp)
                bootstrap = self.command(
                    "ninja", "-C", build, "-t", "commands", bootstrap_target,
                ).stdout
                self.assertNotIn(archive, bootstrap)
                self.assertIn(seed_context, bootstrap.splitlines()[-1])
                self.assertIn(seed_rt_core, bootstrap.splitlines()[-1])
                stage1 = self.command(
                    "ninja", "-C", build, "-t", "commands", stage1_target,
                ).stdout
                self.assertIn(archive, stage1.splitlines()[-1])
                self.assertNotIn(seed_context, stage1.splitlines()[-1])
                self.assertNotIn(seed_rt_core, stage1.splitlines()[-1])
                for output in ("stage1-test-harness/stage1-tests", "scalar-diagnostics/kova-stage2"):
                    with self.subTest(output=output):
                        target = output + suffix
                        query = self.command("ninja", "-C", build, "-t", "query", target).stdout
                        self.assertIn(f"\n    {archive}\n", query)
                        commands = self.command("ninja", "-C", build, "-t", "commands", target)
                        if output == "stage1-test-harness/stage1-tests":
                            compile_commands = [
                                line.replace("\\", "/") for line in commands.stdout.splitlines()
                                if "stage1_test_harness.kova" in line and "--self-link" in line
                            ]
                            self.assertEqual(len(compile_commands), 1)
                            compile_command = compile_commands[0]
                            self.assertIn("--checkout-imports", compile_command)
                            for name, value in (
                                ("KEEL_SOURCE_ROOT", ROOT), ("KEEL_INSTALLED_ROOT", ROOT),
                                ("KEEL_STD_DIR", ROOT / "std"), ("KOVA_STD_DIR", ROOT / "std"),
                            ):
                                self.assertIn(f"{name}={value.as_posix()}", compile_command)
                            staged = (build / "stage1-test-harness/sources").as_posix()
                            self.assertIn(f"{staged}/compiler/stage1_test_harness.kova", compile_command)
                            self.assertNotIn(f"KEEL_INSTALLED_ROOT={staged}", compile_command)
                            self.assertNotIn(f"KEEL_STD_DIR={staged}/std", compile_command)
                            self.assertNotIn(f"KOVA_STD_DIR={staged}/std", compile_command)
                        link = commands.stdout.splitlines()[-1].replace("\\", "/")
                        self.assertNotIn(seed_context, link)
                        if cache_objects == "ON":
                            self.assertRegex(
                                link, r"--link-object .*@.*keel_backend_libs\.rsp.*?/libkova_rt_core\.a",
                            )
                            if platform.system() == "Linux":
                                self.assertLess(link.index(f"/{archive}"), link.rindex("/libkova_rt.a"))
                        else:
                            self.assertIn("--self-link", link)
                            self.assertIn("KEEL_BACKEND_RSP=", link)
                            self.assertNotIn("KOVA_BOOTSTRAP_WITHOUT_RT_CORE", link)

    @unittest.skipUnless(platform.system() in ("Linux", "Darwin"), "Requires a Unix Clang toolchain")
    def test_native_sanitizer_runtime_includes_native_leaf_objects(self):
        clang = shutil.which("clang-23") or shutil.which("clang")
        if clang is None:
            self.skipTest("Clang is unavailable")
        build = self.work / "sanitizers"
        self.configure(build, "-DKEEL_NATIVE_SANITIZER_TESTS=ON", f"-DCMAKE_C_COMPILER={clang}")
        for archive in ("libkova_rt.a", "libkova_rt_sys.a", "libkova_rt_native_sanitizers.a"):
            with self.subTest(archive=archive):
                query = self.command("ninja", "-C", build, "-t", "query", archive).stdout
                self.assertIn("\n    keel_rt_arch.o\n", query)
                # KOV-1432 lowers atomics inline in LLVM.
                self.assertNotIn("keel_rt_atomic.o", query)

        for target in ("kova_runtime_native_sanitizers", "kova_rt_arena_dma_reclaim_sanitizers"):
            with self.subTest(target=target):
                commands = self.command("ninja", "-C", build, "-t", "commands", target)
                link = commands.stdout.splitlines()[-1]
                if platform.system() == "Linux":
                    self.assertRegex(
                        link, r"--start-group\b.*libkova_rt_native_sanitizers\.a\b"
                        r".*libkova_rt_core\.a\b.*--end-group\b",
                    )
                else:
                    self.assertNotIn("--start-group", link)
                    self.assertRegex(
                        link, r"libkova_rt_native_sanitizers\.a\b.*libkova_rt_core\.a\b"
                        r".*libkova_rt_native_sanitizers\.a\b",
                    )

    @unittest.skipUnless(os.name == "nt", "Requires the Windows CMake preset")
    def test_windows_stage1_link_commands_expand_crt(self):
        runtime = "MultiThreaded$<$<IN_LIST:$<CONFIG>,Debug;RelWithDebInfo>:DebugDLL>"
        for config, expected_runtime, libraries in (
            ("Release", "MultiThreaded", ("libcmt.lib", "libvcruntime.lib", "libucrt.lib")),
            ("Debug", "MultiThreadedDebugDLL", ("msvcrtd.lib", "vcruntimed.lib", "ucrtd.lib")),
        ):
            with self.subTest(config=config):
                build = self.work / config
                self.configure(
                    build, "-DKEEL_CACHE_STAGE1_OBJECTS=ON",
                    f"-DCMAKE_BUILD_TYPE={config}", f"-DCMAKE_MSVC_RUNTIME_LIBRARY={runtime}",
                )
                commands = self.command("ninja", "-C", build, "-t", "commands", "stage1-bin/kova.exe").stdout
                for marker, arguments in (
                    ("gen_backend_rsp.py", (f"--msvc-runtime={expected_runtime}",)),
                    ("--link-object", libraries),
                    ("--opt=0 --", libraries),
                ):
                    with self.subTest(command=marker):
                        lines = [line for line in commands.splitlines() if marker in line]
                        self.assertEqual(len(lines), 1, lines)
                        self.assertNotIn("$<", lines[0])
                        for argument in arguments:
                            self.assertIn(argument, lines[0])

    def test_makefiles_backend_response_omits_seed_stub_objects(self):
        target = self.work / "CMakeFiles" / "kova-seed-boot.dir"
        target.mkdir(parents=True)
        sources = sorted((ROOT / "bootstrap").glob("seed_*_stubs.c"))
        sources.append(ROOT / "bootstrap/seed_core_compat.c")
        self.assertTrue(sources)
        for extension in ("o", "obj"):
            with self.subTest(extension=extension):
                stubs = [f"CMakeFiles/kova-seed-boot.dir/bootstrap/{source.name}.{extension}"
                         for source in sources]
                (target / "link.txt").write_text(
                    f"cc {' '.join(stubs)} -o kova-seed-boot libkova_rt.a\n", encoding="utf-8",
                )
                self.command(
                    sys.executable, ROOT / "scripts/gen_backend_rsp.py", self.work,
                    "--msvc-runtime=MultiThreaded",
                )
                response = (self.work / "keel_backend_libs.rsp").read_text(encoding="utf-8")
                for source in sources:
                    with self.subTest(source=source.name):
                        self.assertNotIn(f"{source.name}.{extension}", response)
                self.assertIn("libkova_rt.a", response)

    def test_backend_response_rejects_unexpanded_generator_expressions(self):
        script = ROOT / "scripts/gen_backend_rsp.py"
        rsp = self.work / "keel_backend_libs.rsp"
        ninja = self.work / "build.ninja"
        for library, runtime in (
            ("$$<IF:1,libcpmt,msvcprt>.lib", "MultiThreaded"),
            ("libcpmt.lib", "$<IF:1,MultiThreaded,MultiThreadedDLL>"),
        ):
            with self.subTest(library=library, runtime=runtime):
                ninja.write_text(f"build kova-seed-boot.exe: LINK\n  LINK_LIBRARIES = {library}\n", encoding="utf-8")
                result = self.command(sys.executable, script, self.work, f"--msvc-runtime={runtime}", succeeds=False)
                self.assertIn("unexpanded CMake generator expression", result.stderr)
                self.assertFalse(rsp.exists())

        rsp.write_text("$<IF:1,libcpmt,msvcprt>.lib\n", encoding="utf-8")
        result = self.configure(
            self.work / "prebuilt", f"-DKEEL_BOOTSTRAP_BACKEND_RSP={rsp}",
            f"-DKEEL_PREBUILT_STAGE1_COMPILER={sys.executable}", succeeds=False,
        )
        self.assertIn("Unexpanded generator expression in", result.stderr)

    def test_static_compiler_only_rejects_shared_backend_response(self):
        rsp = self.work / "backend.rsp"
        nested = self.work / "nested backend.rsp"
        # Satisfy the host-shim check before testing static link policy.
        _, current = self.build_host_shim_archives()
        valid_backend = f'"{current}"\n'
        options = ["-DKEEL_BOOTSTRAP_FROM_SEED=OFF", f"-DKOVA_BOOTSTRAP={sys.executable}",
                   f"-DKEEL_BOOTSTRAP_BACKEND_RSP={rsp}"]
        if sys.platform.startswith("linux"):
            sysroot = self.work / "musl"
            (sysroot / "lib").mkdir(parents=True)
            for name in ("libc.a", "crt1.o"):
                (sysroot / "lib" / name).touch()
            options.extend(("-DKOVA_BOOTSTRAP_ALLOW_PREBUILT_STATIC=ON", f"-DKOVA_MUSL_SYSROOT={sysroot}"))
        for mode, library in (("KOVA_STATIC_DIST", "libkova_llvm_bridge.dylib"),
                              ("KOVA_STATIC_TOOLCHAIN", "libLLVM.so.23.1")):
            with self.subTest(mode=mode):
                entry = f'"{self.work / library}"\n'
                if mode == "KOVA_STATIC_TOOLCHAIN":
                    nested.write_text(entry, encoding="utf-8")
                    entry = f'"@{nested}"\n'
                rsp.write_text(valid_backend + entry, encoding="utf-8")
                build = self.work / mode
                result = self.configure(build, *options, f"-D{mode}=ON", succeeds=False)
                self.assertIn("forbids shared backend input", result.stderr)
                self.assertIn(library, result.stderr)

                rsp.write_text(valid_backend + f'"{self.work / "libkova_llvm_bridge.a"}"\n', encoding="utf-8")
                self.configure(build, *options, f"-D{mode}=ON")

    def test_static_response_rejects_backend_library_flags(self):
        script = ROOT / "scripts/gen_backend_rsp.py"
        rsp = self.work / "backend.rsp"
        nested = self.work / "nested backend.rsp"
        for flag in (
            "-lLLVM", "-lLLVM-23", "-lLLVMCore", "-lLLD", "-llldELF",
            "-lkova_llvm_bridge", "-l LLVM", "-l kova_llvm_bridge",
            "-l:libLLVM.so.23", "-l:libkova_llvm_bridge.dylib",
            "-l:backend.dll", "-l:backend.tbd",
        ):
            for indirect in (False, True):
                with self.subTest(flag=flag, indirect=indirect):
                    nested.write_text(flag + "\n", encoding="utf-8")
                    rsp.write_text(f'"@{nested}"\n' if indirect else flag + "\n", encoding="utf-8")
                    result = self.command(
                        sys.executable, script, "--validate-static-response", rsp, succeeds=False,
                    )
                    self.assertIn("forbids shared backend input", result.stderr)
                    self.assertIn(flag.split()[-1], result.stderr)

    def test_static_response_allows_system_and_archive_library_flags(self):
        script = ROOT / "scripts/gen_backend_rsp.py"
        rsp = self.work / "backend.rsp"
        rsp.write_text(
            "-lSystem -lm -lpthread -ldl -lz -lzstd -lcurses -lncurses "
            "-lc++ -lstdc++ -lrt -lc -l m "
            "-l:libLLVM.a -l:libLLD.a -l:libkova_llvm_bridge.a -l :libLLVM.a\n",
            encoding="utf-8",
        )
        self.command(sys.executable, script, "--validate-static-response", rsp)

    def build_host_shim_archives(self):
        shims = (
            "keel_host_clonefile", "keel_host_file_fileno", "keel_host_fsync",
            "keel_host_hard_link", "keel_host_lstat_raw", "keel_host_pwrite", "keel_host_sha256",
        )
        # The legacy archive mentions every shim as an undefined symbol.
        declarations = "".join(f"extern int {shim}(void);\n" for shim in shims)
        calls = " + ".join(f"{shim}()" for shim in shims)
        (self.work / "legacy.c").write_text(
            declarations + f"int legacy(void) {{ return {calls}; }}\n", encoding="utf-8",
        )
        (self.work / "current.c").write_text(
            "".join(f"int {shim}(void) {{ return 0; }}\n" for shim in shims), encoding="utf-8",
        )
        (self.work / "CMakeLists.txt").write_text(
            'cmake_minimum_required(VERSION 3.20)\n'
            'project(backend_fixture LANGUAGES C)\n'
            'add_library(legacy STATIC legacy.c)\n'
            'add_library(current STATIC current.c)\n'
            'file(GENERATE OUTPUT "${CMAKE_BINARY_DIR}/archives.txt"\n'
            '    CONTENT "$<TARGET_FILE:legacy>\\n$<TARGET_FILE:current>\\n")\n',
            encoding="utf-8",
        )
        fixture = self.work / "archives"
        self.command("cmake", "-S", self.work, "-B", fixture, "-G", "Ninja")
        self.command("cmake", "--build", fixture)
        return (fixture / "archives.txt").read_text(encoding="utf-8").splitlines()

    def test_prebuilt_backend_requires_defined_host_shims(self):
        legacy, current = self.build_host_shim_archives()
        compiler = self.work / "bootstrap.py"
        compiler.touch()
        rsp = self.work / "keel_backend_libs.rsp"
        hook = self.work / "capture-bootstrap.cmake"
        hook.write_text(
            'get_property(languages GLOBAL PROPERTY ENABLED_LANGUAGES)\n'
            'file(WRITE "${CMAKE_BINARY_DIR}/bootstrap-mode.txt"\n'
            '    "${_keel_compiler_only}\\n${KOVA_BOOTSTRAP}\\n${KEEL_BOOTSTRAP_FROM_SEED}\\n${languages}\\n")\n',
            encoding="utf-8",
        )
        options = (
            f"-DKOVA_PREBUILT_COMPILER={compiler.as_posix()}", "-DKEEL_BOOTSTRAP_FROM_SEED=ON",
            f"-DCMAKE_PROJECT_kova_INCLUDE={hook.as_posix()}",
        )
        for archive, mode in ((legacy, ""), (current, "ON")):
            with self.subTest(archive=archive):
                rsp.write_text(f'"{archive}"\n', encoding="utf-8")
                build = self.work / Path(archive).stem
                result = self.configure(build, *options)
                actual_mode, bootstrap, from_seed, languages = (
                    (build / "bootstrap-mode.txt").read_text(encoding="utf-8").splitlines()
                )
                self.assertEqual(actual_mode, mode)
                self.assertEqual(bootstrap, compiler.as_posix())
                self.assertEqual(from_seed, "OFF")
                if mode:
                    self.assertEqual(languages, "NONE")
                else:
                    self.assertIn("C", languages.split(";"))
                    self.assertIn("missing required keel_host_* shims", result.stdout)

        rsp.write_text(f'"{legacy}"\n', encoding="utf-8")
        result = self.configure(
            self.work / "explicit-legacy", *options, f"-DKEEL_BOOTSTRAP_BACKEND_RSP={rsp}", succeeds=False,
        )
        self.assertIn("missing required keel_host_* shims", " ".join(result.stderr.split()))
        self.assertIn("keel_host_hard_link", result.stderr)

        # A build-tree response file names only the C runtime. Self-link
        # also loads the sibling pure-Kova archive containing the host shims.
        shutil.copyfile(current, self.work / "libkova_rt_core.a")
        for name in ("libkova_rt.a", "kova_rt.lib"):
            with self.subTest(runtime=name):
                runtime = self.work / name
                shutil.copyfile(legacy, runtime)
                rsp.write_text(f'"{runtime.as_posix()}"\n', encoding="utf-8")
                build_dir = self.work / f"split-{name}"
                self.configure(build_dir, *options, f"-DKEEL_BOOTSTRAP_BACKEND_RSP={rsp}")
                stage1 = self.command(
                    "ninja", "-C", build_dir, "-t", "commands", f"stage1-bin/kova{'.exe' if os.name == 'nt' else ''}",
                ).stdout
                self.assertNotIn("keel_seed_context_compat", stage1.splitlines()[-1])
                self.assertNotIn("keel_seed_rt_core_compat", stage1.splitlines()[-1])

    def test_compiler_only_stage1_omits_seed_compat_with_rt_core(self):
        legacy, current = self.build_host_shim_archives()
        suffix = ".exe" if os.name == "nt" else ""
        stage1_target = f"stage1-bin/kova{suffix}"
        # Use a native-named (non-.py) bootstrap fixture so KovaBootstrapSources.cmake
        # actually builds keel_seed_context_compat / keel_seed_rt_core_compat.
        native_boot = self.work / f"kova-native-boot{suffix}"
        if os.name == "nt":
            native_boot.touch()
        else:
            native_boot.write_text("#!/bin/sh\necho 'kova 0.5.2'\n", encoding="utf-8")
            native_boot.chmod(0o755)
        options = (
            f"-DKOVA_BOOTSTRAP={native_boot.as_posix()}",
            "-DKEEL_BOOTSTRAP_FROM_SEED=OFF",
        )

        # (a) WITHOUT libkova_rt_core.a in backend inputs or sibling dir:
        # both compat archives MUST be passed to stage1-bin/kova.
        no_core_dir = self.work / "no-core"
        no_core_dir.mkdir()
        no_core_rt = no_core_dir / "libkova_rt.a"
        shutil.copyfile(current, no_core_rt)
        no_core_rsp = no_core_dir / "keel_backend_libs.rsp"
        no_core_rsp.write_text(f'"{no_core_rt.as_posix()}"\n', encoding="utf-8")
        build_no_core = self.work / "build-no-core"
        self.configure(build_no_core, *options, f"-DKEEL_BOOTSTRAP_BACKEND_RSP={no_core_rsp}")
        cmd_no_core = self.command(
            "ninja", "-C", build_no_core, "-t", "commands", stage1_target,
        ).stdout.splitlines()[-1]
        self.assertIn("keel_seed_context_compat", cmd_no_core)
        self.assertIn("keel_seed_rt_core_compat", cmd_no_core)

        # (b) WITH sibling libkova_rt_core.a (implicit discovery):
        # both compat archives MUST be omitted from stage1-bin/kova.
        sibling_dir = self.work / "sibling-core"
        sibling_dir.mkdir()
        sibling_rt = sibling_dir / "libkova_rt.a"
        sibling_core = sibling_dir / "libkova_rt_core.a"
        shutil.copyfile(legacy, sibling_rt)
        shutil.copyfile(current, sibling_core)
        sibling_rsp = sibling_dir / "keel_backend_libs.rsp"
        sibling_rsp.write_text(f'"{sibling_rt.as_posix()}"\n', encoding="utf-8")
        build_sibling = self.work / "build-sibling-core"
        self.configure(build_sibling, *options, f"-DKEEL_BOOTSTRAP_BACKEND_RSP={sibling_rsp}")
        cmd_sibling = self.command(
            "ninja", "-C", build_sibling, "-t", "commands", stage1_target,
        ).stdout.splitlines()[-1]
        self.assertNotIn("keel_seed_context_compat", cmd_sibling)
        self.assertNotIn("keel_seed_rt_core_compat", cmd_sibling)

        # (c) WITH explicit libkova_rt_core.a in backend RSP:
        # both compat archives MUST be omitted from stage1-bin/kova.
        explicit_rsp = sibling_dir / "keel_backend_libs_explicit.rsp"
        explicit_rsp.write_text(f'"{sibling_rt.as_posix()}"\n"{sibling_core.as_posix()}"\n', encoding="utf-8")
        build_explicit = self.work / "build-explicit-core"
        self.configure(build_explicit, *options, f"-DKEEL_BOOTSTRAP_BACKEND_RSP={explicit_rsp}")
        cmd_explicit = self.command(
            "ninja", "-C", build_explicit, "-t", "commands", stage1_target,
        ).stdout.splitlines()[-1]
        self.assertNotIn("keel_seed_context_compat", cmd_explicit)
        self.assertNotIn("keel_seed_rt_core_compat", cmd_explicit)

    def test_prebuilt_backend_shim_archive_formats(self):
        shims = (
            "keel_host_clonefile", "keel_host_file_fileno", "keel_host_fsync",
            "keel_host_hard_link", "keel_host_lstat_raw", "keel_host_pwrite", "keel_host_sha256",
        )
        checker = ROOT / "cmake" / "check_bootstrap_host_shims.py"

        def member(name, data=b""):
            return (
                name.ljust(16, b" ")
                + b"0".ljust(12, b" ")
                + b"0".ljust(6, b" ")
                + b"0".ljust(6, b" ")
                + b"644".ljust(8, b" ")
                + f"{len(data):<10}".encode()
                + b"`\n"
                + data
                + b"\n" * (len(data) % 2)
            )

        def extended_member(name, data=b""):
            return member(
                f"#1/{len(name)}".encode(),
                name + data,
            )

        def archive(magic, members):
            return magic + b"".join(members)

        def gnu_symbols(names, width=4):
            offsets = b"".join(b"\0" * width for _ in names)
            names_data = b"".join(name + b"\0" for name in names)
            count = len(names).to_bytes(width, "big")
            return count + offsets + names_data

        def macho_symbols(names, width=4):
            strings = b"".join(name + b"\0" for name in names)
            position = 0
            entries = []
            for name in names:
                entries.append(
                    position.to_bytes(width, "little") + b"\0" * width
                )
                position += len(name) + 1
            table = b"".join(entries)
            table = len(table).to_bytes(width, "little") + table
            return (
                table
                + len(strings).to_bytes(width, "little")
                + strings
            )

        shims = tuple(shim.encode() for shim in shims)
        fixtures = {
            "gnu-thin": archive(
                b"!<thin>\n",
                [member(b"/", gnu_symbols(shims)), member(b"//", b"leaf.o/\n")],
            ),
            "bsd-extended": archive(
                b"!<arch>\n",
                [extended_member(b"__.SYMDEF SORTED", macho_symbols([b"_" + shim for shim in shims]))],
            ),
            "gnu-extra-underscore": archive(
                b"!<arch>\n",
                [member(b"/", gnu_symbols([b"_" + shim for shim in shims]))],
            ),
        }

        for name, contents in fixtures.items():
            with self.subTest(name=name):
                path = self.work / f"{name}.a"
                path.write_bytes(contents)
                result = self.command(sys.executable, checker, path, succeeds=name != "gnu-extra-underscore")
                if name == "gnu-extra-underscore":
                    self.assertEqual(
                        sorted(result.stdout.strip().split(", ")),
                        sorted(shim.decode() for shim in shims),
                    )

    def build_cached_compiler_fixture(self):
        source = self.work / "compiler fixture"
        source.mkdir()
        (source / "CMakeLists.txt").write_text('''\
cmake_minimum_required(VERSION 3.20)
project(cached_compiler_fixture LANGUAGES C)
add_library(fixture_object OBJECT object.c)
add_executable(compiler compiler.c)
add_dependencies(compiler fixture_object)
target_compile_definitions(compiler PRIVATE "FIXTURE_OBJECT=\\\"$<TARGET_OBJECTS:fixture_object>\\\"")
''', encoding="utf-8")
        (source / "object.c").write_text("int fixture_symbol;\n", encoding="utf-8")
        (source / "compiler.c").write_text(r'''
#include <errno.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#ifdef _WIN32
#include <direct.h>
#endif

static int make_parent_directories(const char *path) {
    char *parent = malloc(strlen(path) + 1);
    if (!parent) return 1;
    strcpy(parent, path);
    for (char *cursor = parent + 1; *cursor; ++cursor) {
        if (*cursor != '/'
#ifdef _WIN32
            && *cursor != '\\'
#endif
        ) continue;
#ifdef _WIN32
        if (cursor == parent + 2 && parent[1] == ':') continue;
#endif
        char separator = *cursor;
        *cursor = '\0';
#ifdef _WIN32
        int result = _mkdir(parent);
#else
        int result = mkdir(parent, 0777);
#endif
        *cursor = separator;
        if (result != 0 && errno != EEXIST) {
            free(parent);
            return 1;
        }
    }
    free(parent);
    return 0;
}

static void escape_path(FILE *output, const char *path) {
    for (const char *cursor = path; *cursor; ++cursor) {
        char character = *cursor;
#ifdef _WIN32
        if (character == '\\') character = '/';
        if (character == ':' && cursor == path + 1) {
            fputc(character, output);
            continue;
        }
#endif
        if (strchr(" \t#:\\", character)) fputc('\\', output);
        if (character == '$') fputc('$', output);
        fputc(character, output);
    }
}

int main(int argc, char **argv) {
    if (argc < 4 || strcmp(argv[1], "build") != 0) return 1;
    const char *output_path = NULL;
    const char *depfile_path = NULL;
    for (int i = 2; i + 1 < argc; ++i) {
        if (strcmp(argv[i], "-o") == 0) output_path = argv[++i];
        else if (strcmp(argv[i], "--emit-depfile") == 0) depfile_path = argv[++i];
    }
    if (!output_path || make_parent_directories(output_path)) return 1;
    FILE *input = fopen(FIXTURE_OBJECT, "rb");
    FILE *output = fopen(output_path, "wb");
    if (!input || !output) return 1;
    int byte;
    while ((byte = fgetc(input)) != EOF) {
        if (fputc(byte, output) == EOF) return 1;
    }
    int failed = ferror(input);
    failed |= fclose(input) != 0;
    failed |= fclose(output) != 0;
    if (failed) return 1;
    if (depfile_path) {
        if (make_parent_directories(depfile_path)) return 1;
        FILE *depfile = fopen(depfile_path, "wb");
        if (!depfile) return 1;
        escape_path(depfile, output_path);
        fputs(": ", depfile);
        escape_path(depfile, argv[2]);
        fputc('\n', depfile);
        failed = ferror(depfile);
        failed |= fclose(depfile) != 0;
    }
    return failed;
}
''', encoding="utf-8")
        build = self.work / "compiler build"
        self.command("cmake", "-S", source, "-B", build, "-G", "Ninja")
        self.command("cmake", "--build", build)
        return build / ("compiler.exe" if os.name == "nt" else "compiler")

    def test_cached_wasm_archives(self):
        cache = self.work / "cache"
        cache.mkdir()
        packs = ("kova_rt_wasip2", "kova_rt_micro_wasm32", "kova_rt_math_wasm64_pic")
        for archive in (*RUNTIME_ARCHIVES, *packs):
            (cache / f"lib{archive}.a").write_bytes(b"!<arch>\n")
        build = self.work / "build"
        self.configure(build, f"-DKEEL_PREBUILT_RUNTIME_DIR={cache}")
        self.command("cmake", "--build", build, "--target", "kova_rt_wasm")
        for archive in packs:
            self.assertEqual((build / f"lib{archive}.a").read_bytes(), b"!<arch>\n")

    def test_publish_with_cached_runtime_compiler_and_bridge(self):
        cache = self.work / "cache"
        cache.mkdir()
        suffix = ".exe" if os.name == "nt" else ""
        compiler = self.fake_compiler(cache)
        for archive in (*RUNTIME_ARCHIVES, "kova_llvm_bridge", "kova_rt_wasip2"):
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
            f"-DKEEL_PREBUILT_LLVM_BRIDGE={cache / 'libkova_llvm_bridge.a'}",
            f"-DKEEL_BOOTSTRAP_SEED={self.work / 'missing-seed.bc'}",
            f"-DCMAKE_PROGRAM_PATH={launchers}",
            "-DCMAKE_C_COMPILER_LAUNCHER=",
            "-DKEEL_USE_CCACHE=AUTO",
            env=env,
        )
        tests = self.registered_tests(build)
        self.assertIn("kova_llvm_bridge_abi_tests", tests)
        self.assertIn("kova_rt_core_mem_tests", tests)
        self.assertIn("kova_obsd_help" if os.name == "nt" else "kova_obs_client_cursor_tests", tests)

        graph = (build / "build.ninja").read_text(encoding="utf-8")
        self.assertNotIn("Materializing Stage-1", graph)
        self.assertIn("KEEL_GLOBAL_CACHE_DIR=", graph)
        self.assertIn(shared_cache.name, graph)
        runtime_commands = self.command(
            "ninja", "-C", build, "-t", "commands", "kova_rt_core",
        ).stdout.replace("\\", "/")
        self.assertNotIn("/runtime/native/", runtime_commands)

        cxx = self.command("ninja", "-C", build, "-t", "commands", "kova_rt_sync_tests").stdout
        c = self.command("ninja", "-C", build, "-t", "commands", "kova-seed-boot").stdout
        self.assertIn(f"sccache{suffix}", cxx)
        self.assertNotIn(f"sccache{suffix}", c)
        self.assertNotIn("keel_bootstrap_wait_core", c)
        for source in ("seed_core_compat.c", "seed_sim_stubs.c"):
            self.assertIn(source, c)

        self.command("cmake", "--build", build, "--target", "kova")
        self.assertFalse((build / f"kova-seed-boot{suffix}").exists())
        for name in ("stage1-bin/kova", "kova"):
            self.assertEqual((build / f"{name}{suffix}").read_bytes(), compiler.read_bytes())
        for archive in RUNTIME_ARCHIVES:
            candidates = (build / f"lib{archive}.a", build / f"{archive}.lib")
            self.assertTrue(any(path.is_file() for path in candidates), f"{archive} was not copied")
        self.assertEqual((build / "libkova_rt_wasip2.a").read_bytes(), b"!<arch>\n")
        self.assertTrue((build / "libkova_rt_core.a").read_bytes().startswith(b"!<arch>\n"))
        self.assertNotIn("$<", (build / "keel_backend_libs.rsp").read_text(encoding="utf-8"))

    def test_runtime_core_cache_reuses_archive_until_source_inputs_change(self):
        source = self.work / "checkout"
        shutil.copytree(ROOT, source, ignore=shutil.ignore_patterns(".git", "build", "__pycache__"))
        compiler = self.fake_compiler(self.work)
        runtime = self.work / "runtime"
        runtime.mkdir()
        for archive in RUNTIME_ARCHIVES:
            (runtime / f"lib{archive}.a").write_bytes(b"!<arch>\n")
        bridge = runtime / "libkova_llvm_bridge.a"
        bridge.write_bytes(b"!<arch>\n")
        probe = source / "runtime/cache_probe.kova"
        probe.write_text("package rt.cache_probe\n", encoding="utf-8")

        def configure(build, producer="producer", *options):
            subprocess.run(
                ["cmake", "--preset", self.release_preset, "-B", build,
                 f"-DKEEL_PREBUILT_STAGE1_COMPILER={compiler}",
                 f"-DKEEL_PREBUILT_RUNTIME_DIR={runtime}",
                 f"-DKEEL_PREBUILT_LLVM_BRIDGE={bridge}",
                 f"-DKEEL_RUNTIME_CORE_PRODUCER_KEY={producer}", *options],
                cwd=source, check=True, capture_output=True, text=True, timeout=120,
            )

        cold = self.work / "cold"
        archive = "libkova_rt_core.a"
        configure(cold)
        self.command("cmake", "--build", cold, "--target", "kova_rt_core")
        cache = self.work / "cached runtime core"
        cache.mkdir()
        for name in (archive, "kova_rt_core.inputs"):
            shutil.copy2(cold / name, cache / name)

        build = self.work / "warm"
        option = f"-DKEEL_PREBUILT_RUNTIME_CORE_DIR={cache}"
        configure(build, "producer", option)
        warm = self.command("cmake", "--build", build, "--target", "kova")
        self.assertNotIn("Compiling Kova runtime object", warm.stdout)
        self.assertEqual((build / archive).read_bytes(), (cache / archive).read_bytes())

        def assert_recompiled():
            result = self.command("cmake", "--build", build, "--target", "kova")
            self.assertIn("Compiling Kova runtime object", result.stdout)

        configure(build, "new-producer", option)
        assert_recompiled()
        configure(build, "producer", option)
        self.command("cmake", "--build", build, "--target", "kova")

        added = source / "runtime/cache_added.kova"
        added.write_text("package rt.cache_added\n", encoding="utf-8")
        assert_recompiled()
        added.unlink()
        self.command("cmake", "--build", build, "--target", "kova")

        probe.write_text("package rt.cache_probe\n// edited\n", encoding="utf-8")
        assert_recompiled()
        probe.write_text("package rt.cache_probe\n", encoding="utf-8")
        self.command("cmake", "--build", build, "--target", "kova")
        probe.unlink()
        assert_recompiled()

    def test_default_seed_cache_flag_matches_bootstrap_mode(self):
        compiler = self.fake_compiler(self.work)
        custom_seed = self.work / "custom.bc"
        custom_seed.write_bytes(b"BC\xc0\xde")
        offline_env = {
            **os.environ,
            "KEEL_GLOBAL_CACHE_DIR": str(self.work / "empty-cas"),
            "KOVA_SEED_BASE_URL": "http://127.0.0.1:1",
        }
        for name, expected, options, env in (
            ("default-seed", "ON", ("-DKEEL_BOOTSTRAP_FROM_SEED=ON", "-DKOVA_AUTO_BOOTSTRAP_CACHE=OFF"), None),
            ("prebuilt-kova", "OFF", (f"-DKOVA_PREBUILT_COMPILER={compiler}",), offline_env),
            ("cached-stage1", "OFF", (f"-DKEEL_PREBUILT_STAGE1_COMPILER={compiler}",), offline_env),
            ("custom-seed", "OFF", (f"-DKEEL_BOOTSTRAP_SEED={custom_seed}", "-DKEEL_BOOTSTRAP_FROM_SEED=ON"), offline_env),
        ):
            with self.subTest(mode=name):
                build = self.work / f"seed-flag-{name}"
                self.configure(build, *options, env=env)
                cache = (build / "CMakeCache.txt").read_text(encoding="utf-8")
                self.assertIn(f"KOVA_BOOTSTRAP_USES_DEFAULT_SEED:INTERNAL={expected}", cache)


if __name__ == "__main__":
    unittest.main()
