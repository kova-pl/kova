"""Regression tests for S3 4-platform static host toolchain contracts [KOV-1030]."""

import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
SETUP_POSIX = ROOT / "scripts" / "setup_posix_static_llvm.sh"
GEN_RSP = ROOT / "scripts" / "gen_backend_rsp.py"
TOOLCHAIN_SDK_LOCK = ROOT / "toolchain-sdk.lock.json"
FETCH_TOOLCHAIN_SDK = ROOT / "scripts" / "fetch_toolchain_sdk.py"
RELEASE_YML = ROOT / ".github" / "workflows" / "release.yml"
NIGHTLY_YML = ROOT / ".github" / "workflows" / "nightly.yml"
NIGHTLY_BUILD_YML = ROOT / ".github" / "workflows" / "_nightly-build.yml"
CI_YML = ROOT / ".github" / "workflows" / "ci.yml"


class CompilerStackTests(unittest.TestCase):
    def test_apple_cxx_tmo_guard_is_capability_checked(self):
        cmake = (ROOT / "CMakeLists.txt").read_text(encoding="utf-8")
        guard = re.search(
            r"if\(APPLE AND CMAKE_CXX_COMPILER_LOADED\)\n"
            r"(.*?)\nendif\(\)", cmake, re.DOTALL,
        )
        self.assertIsNotNone(guard)
        body = guard.group(1)
        self.assertIn("include(CheckCXXCompilerFlag)", body)
        self.assertIn(
            'check_cxx_compiler_flag("-fno-typed-cxx-new-delete" '
            "KOVA_CXX_SUPPORTS_NO_TYPED_NEW_DELETE)",
            body,
        )
        self.assertIn(
            "add_compile_options($<$<COMPILE_LANGUAGE:CXX>:-fno-typed-cxx-new-delete>)",
            body,
        )
        self.assertIn("if(KOVA_CXX_SUPPORTS_NO_TYPED_NEW_DELETE)", body)

    def test_compiler_stack_reserves_leave_user_defaults_unchanged(self):
        cmake = (ROOT / "CMakeLists.txt").read_text(encoding="utf-8")
        linker = (ROOT / "compiler/llvm_lower_link.kova").read_text(encoding="utf-8")
        self.assertIn("-Wl,-stack_size,0x2000000", cmake)
        self.assertIn("_keel_seed_link_before -dead_strip -stack_size 0x2000000", cmake)
        self.assertIn("-z stack-size=33554432", cmake)
        self.assertIn("/subsystem:console /OPT:REF /STACK:33554432", cmake)
        self.assertIn('if options.self_link && !shared { args.push("-stack_size"); args.push("0x2000000") }', linker)
        for prefix in ("stack-size=", "/STACK:"):
            with self.subTest(prefix=prefix):
                self.assertIn(f'if options.self_link {{ "{prefix}33554432" }} else {{ "{prefix}8388608" }}', linker)


class SetupPosixStaticLlvmTests(unittest.TestCase):
    def run_setup(self, *args):
        return subprocess.run(
            ["bash", str(SETUP_POSIX), *args],
            capture_output=True, text=True, check=False,
        )

    def test_print_plan_for_all_posix_targets(self):
        expected = {
            "linux-x86_64": ("linux", "x86_64", "X86;WebAssembly", "x86_64-unknown-linux-musl", None),
            "linux-aarch64": ("linux", "aarch64", "AArch64;WebAssembly", "aarch64-unknown-linux-musl", None),
            "macos-arm64": ("macos", "arm64", "AArch64;WebAssembly", None, "13.0"),
        }
        for target, (os_kind, arch, families, triple, macos_min) in expected.items():
            with self.subTest(target=target):
                res = self.run_setup("--target", target, "--print-plan")
                self.assertEqual(res.returncode, 0, res.stderr)
                plan = json.loads(res.stdout)
                self.assertEqual(plan["os"], os_kind)
                self.assertEqual(plan["arch"], arch)
                self.assertEqual(plan["llvm_targets_to_build"], families)
                self.assertEqual(plan["musl_triple"], triple)
                self.assertEqual(plan["macos_deployment_target"], macos_min)
                self.assertFalse(plan["shared_libs_allowed"])

    def test_verify_only_accepts_pure_static_sdk_and_rejects_stray_shared_libs(self):
        with tempfile.TemporaryDirectory() as tmp:
            sdk = Path(tmp) / "sdk"
            musl = Path(tmp) / "musl"
            plan = json.loads(
                self.run_setup("--target", "linux-x86_64", "--print-plan").stdout
            )
            for rel in plan["required_artifacts"]:
                path = sdk / rel
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(b"!<arch>\n")
            (musl / "lib").mkdir(parents=True, exist_ok=True)
            for crt in ("crt1.o", "crti.o", "crtn.o", "libc.a", "libcompiler_rt.a", "libz.a"):
                (musl / "lib" / crt).write_bytes(b"stub")
            (musl / "include").mkdir()
            for header in ("zlib.h", "zconf.h"):
                (musl / "include" / header).touch()

            ok = self.run_setup(
                "--target", "linux-x86_64", "--sdk-dir", str(sdk),
                "--musl-dir", str(musl), "--verify-only",
            )
            self.assertEqual(ok.returncode, 0, ok.stderr)

            stray = sdk / "lib" / "libzstd.so.1"
            stray.write_bytes(b"shared")
            bad = self.run_setup(
                "--target", "linux-x86_64", "--sdk-dir", str(sdk),
                "--musl-dir", str(musl), "--verify-only",
            )
            self.assertNotEqual(bad.returncode, 0)
            self.assertIn("forbidden shared library", bad.stderr)
            stray.unlink()

            musl_so = musl / "lib" / "libc.so"
            musl_so.write_bytes(b"shared")
            bad_musl = self.run_setup(
                "--target", "linux-x86_64", "--sdk-dir", str(sdk),
                "--musl-dir", str(musl), "--verify-only",
            )
            self.assertNotEqual(bad_musl.returncode, 0)
            self.assertIn("forbidden shared library", bad_musl.stderr)

    def test_openssl_configure_keeps_static_link_flags_separate_and_thread_safe(self):
        script = SETUP_POSIX.read_text(encoding="utf-8")
        common_flags = re.search(
            r'^[ \t]*DEP_COMMON_LINK_FLAGS="([^"]*)"$', script, re.MULTILINE
        )
        self.assertIsNotNone(common_flags)
        self.assertIn("-fuse-ld=lld", common_flags.group(1))
        self.assertIn("--rtlib=compiler-rt", common_flags.group(1))
        self.assertIn("--unwindlib=none", common_flags.group(1))
        self.assertNotIn("-static", common_flags.group(1))

        link_flags = re.search(
            r'^[ \t]*DEP_LINK_FLAGS="([^"]*)"$', script, re.MULTILINE
        )
        self.assertIsNotNone(link_flags)
        self.assertIn("${DEP_COMMON_LINK_FLAGS}", link_flags.group(1))
        self.assertIn("-static", link_flags.group(1))

        openssl = re.search(
            r'CFLAGS="\$DEP_CFLAGS" LDFLAGS="\$DEP_COMMON_LINK_FLAGS" \\\n'
            r'\s*perl \./Configure "\$openssl_target".*?no-apps',
            script,
            re.DOTALL,
        )
        self.assertIsNotNone(openssl)
        configure = openssl.group(0)
        self.assertNotIn("-static", configure)
        for arg in ("threads", "no-shared", "no-module", "no-dso"):
            self.assertIn(arg, configure)

        config_lines = script.splitlines()
        thread_guard = next(
            (
                index for index, line in enumerate(config_lines)
                if (
                    "if ! grep -Eq '^[[:space:]]*#[[:space:]]*define[[:space:]]+"
                    "OPENSSL_THREADS([[:space:]]|$)' include/openssl/configuration.h"
                    in line
                )
            ),
            None,
        )
        self.assertIsNotNone(thread_guard)
        guard_tail = "\n".join(config_lines[thread_guard + 1:thread_guard + 3])
        self.assertIn("without thread support", guard_tail)
        self.assertIn("exit 1", guard_tail)

    def cmake(self):
        return "\n".join(
            (ROOT / path).read_text(encoding="utf-8")
            for path in (
                "CMakeLists.txt",
                "cmake/KovaOptions.cmake",
                "cmake/KovaHostToolchain.cmake",
                "cmake/KovaRuntimeTargets.cmake",
                "cmake/KovaBootstrapSources.cmake",
                "cmake/KovaTestSuites.cmake",
            )
        )

    def test_static_musl_keeps_os_runtime_independent_of_openssl(self):
        os_crypto = (ROOT / "runtime" / "native" / "rt_os_crypto.c").read_text(
            encoding="utf-8"
        )
        self.assertIn("keel_crypto_random_bytes", os_crypto)
        for binding in ("HMAC(", "EVP_sha256", "KEEL_HAS_STATIC_CRYPTO", "openssl/"):
            self.assertNotIn(binding, os_crypto)

        openssl = (ROOT / "runtime" / "native" / "rt_crypto_openssl.c").read_text(
            encoding="utf-8"
        )
        for binding in ("HMAC(", "EVP_sha256", "KEEL_HAS_STATIC_CRYPTO"):
            self.assertIn(binding, openssl)

    def test_static_musl_binds_crypto_into_keel_rt_and_crypto_archive(self):
        cmake = self.cmake()
        for archive in ("libssl.a", "libcrypto.a"):
            self.assertEqual(cmake.count(f"find_file(_keel_static_{archive[3:-2]} {archive}"), 1)
        runtime_sources = re.search(
            r"add_library\(kova_rt_sys_objects OBJECT\n(.*?)\n\)",
            cmake,
            re.DOTALL,
        )
        self.assertIsNotNone(runtime_sources)
        for source in ("runtime/native/rt_os_crypto.c", "runtime/native/rt_crypto_openssl.c"):
            self.assertIn(source, runtime_sources.group(1))
        static_binding = re.search(
            r"if\(_keel_static_crypto\)\n"
            r"(.*?)\nendif\(\)",
            cmake,
            re.DOTALL,
        )
        self.assertIsNotNone(static_binding)
        self.assertIn(
            "set_source_files_properties(runtime/native/rt_crypto_openssl.c runtime/native/rt_crypto_provider.c",
            static_binding.group(1),
        )
        self.assertIn(
            'COMPILE_DEFINITIONS KEEL_HAS_STATIC_CRYPTO INCLUDE_DIRECTORIES "${_keel_crypto_includes}"',
            static_binding.group(1),
        )
        self.assertIn(
            "target_compile_definitions(kova_rt_tls_static PRIVATE KEEL_TLS_STATIC_AWS_LC)",
            cmake,
        )
        crypto = re.search(
            r"if\(_keel_static_crypto AND NOT KEEL_PREBUILT_RUNTIME_DIR\)\n"
            r"(.*?)\nelseif\(NOT KEEL_PREBUILT_RUNTIME_DIR\)",
            cmake,
            re.DOTALL,
        )
        self.assertIsNotNone(crypto)
        self.assertIn('"${_keel_static_crypto}"', crypto.group(1))
        self.assertIn("add_library(kova_crypto_rt STATIC IMPORTED GLOBAL)", crypto.group(1))
        self.assertIn('"${CMAKE_CURRENT_BINARY_DIR}/${CMAKE_STATIC_LIBRARY_PREFIX}kova_crypto_rt', crypto.group(1))
        self.assertIn(
            '${_keel_rt_system_libraries} kova_crypto_rt)',
            cmake,
        )
        self.assertNotIn(
            "target_sources(kova_rt_os_crypto_tests PRIVATE runtime/native/rt_os_crypto.c)",
            cmake,
        )

    def test_nightly_runtime_cache_hashes_native_configuration(self):
        self.assertIn("uses: ./.github/workflows/_nightly-build.yml", NIGHTLY_YML.read_text(encoding="utf-8"))
        workflow = NIGHTLY_BUILD_YML.read_text(encoding="utf-8")
        self.assertIn("scripts/ci_cache_helper.py native-keys", workflow)
        self.assertIn("--llvm-root", workflow)
        self.assertIn("--github-output", workflow)
        self.assertIn("runtime_action_key", workflow)
        self.assertNotIn("NATIVE_CONFIG_HASH:", workflow)

    def test_release_workflow_does_not_restore_a_stale_runtime_cache(self):
        workflow = RELEASE_YML.read_text(encoding="utf-8")
        self.assertNotIn("kova-ci-cache/runtime", workflow)
        self.assertNotIn("runtime_action_key", workflow)

    def test_windows_sdk_dependencies_are_pinned_before_llvm_discovery(self):
        cmake = self.cmake()
        sdk = cmake.index("The pinned Windows SDK relocates vcpkg")
        llvm = cmake.index("find_package(LLVM REQUIRED CONFIG HINTS")
        self.assertLess(sdk, llvm)
        discovery = " ".join(cmake[sdk:llvm].split())
        prefix = "${_keel_vcpkg_static_prefix}"
        self.assertNotIn("CMAKE_TOOLCHAIN_FILE", discovery)
        for snippet in (
            "find_library(_keel_sdk_zlib NAMES libzs zlibstatic zlib",
            "find_path(_keel_sdk_zlib_include NAMES zlib.h",
            'set(ZLIB_LIBRARY "${_keel_sdk_zlib}" CACHE FILEPATH',
            'set(ZLIB_INCLUDE_DIR "${_keel_sdk_zlib_include}" CACHE PATH',
            f'set(ZLIB_ROOT "{prefix}")',
            f'find_package(zstd CONFIG QUIET PATHS "{prefix}/share/zstd" "{prefix}/lib/cmake/zstd" NO_DEFAULT_PATH',
            f'find_package(LibXml2 CONFIG QUIET PATHS "{prefix}/share/libxml2" "{prefix}/lib/cmake/libxml2" NO_DEFAULT_PATH',
            "find_library(_keel_vcpkg_zstd NAMES zstd zstd_static",
            "find_library(_keel_vcpkg_libxml2 NAMES libxml2 xml2",
            "find_path(_keel_vcpkg_libxml2_include NAMES libxml/parser.h",
            "_keel_require_sdk_target(ZLIB::ZLIB)",
            "_keel_require_sdk_target(zstd::libzstd_static)",
            "_keel_require_sdk_target(LibXml2::LibXml2)",
            'file(REAL_PATH "${path}" resolved_path)',
            'cmake_path(IS_PREFIX sdk_prefix "${resolved_path}" NORMALIZE in_sdk)',
            'message(FATAL_ERROR "${source} points outside the Windows SDK',
        ):
            with self.subTest(snippet=snippet):
                self.assertIn(snippet, discovery)
        for result in (
            "_keel_sdk_zlib", "_keel_sdk_zlib_include", "_keel_vcpkg_zstd",
            "_keel_vcpkg_libxml2", "_keel_vcpkg_libxml2_include",
        ):
            with self.subTest(result=result):
                self.assertRegex(
                    discovery,
                    rf"find_(?:library|path)\({result} [^)]*NO_DEFAULT_PATH [^)]*REQUIRED\)",
                )

    @unittest.skipUnless(shutil.which("cmake"), "cmake is unavailable")
    def test_windows_static_sdk_prefix_fails_closed(self):
        cmake = self.cmake()
        start = cmake.index("    # The pinned Windows SDK relocates vcpkg")
        end = cmake.index("    if(_keel_vcpkg_static_prefix AND IS_DIRECTORY", start)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sdk = root / "sdk with spaces"
            bundled = sdk / "vcpkg-installed"
            explicit = sdk / "custom-vcpkg"
            external = root / "sdk with spaces-host"
            missing = root / "incomplete-sdk"
            triplet = "x64-windows-static"
            for installed in (bundled, explicit, external):
                (installed / triplet / "lib").mkdir(parents=True)
            (missing / "vcpkg-installed" / triplet).mkdir(parents=True)

            script = root / "check-prefix.cmake"
            script.write_text(
                "cmake_minimum_required(VERSION 3.20)\n" + cmake[start:end]
                + 'if(_keel_vcpkg_static_prefix)\n'
                + '    file(REAL_PATH "${_keel_vcpkg_static_prefix}" selected_prefix)\n'
                + '    message(STATUS "selected=${selected_prefix}")\n'
                + 'endif()\n',
                encoding="utf-8",
            )
            outside_error = "VCPKG_INSTALLED_DIR points outside the Windows SDK"
            missing_lib_error = "Windows static toolchain SDK is missing"
            missing_root_error = "Windows static toolchain requires VCPKG_INSTALLED_DIR or LLVM_ROOT"
            cases = [
                ("bundled", sdk, "", bundled),
                ("normalized explicit", sdk, bundled / ".." / explicit.name, explicit),
                ("explicit only", "", explicit, explicit),
                ("external sibling", sdk, external, outside_error),
                ("missing bundled lib", missing, "", missing_lib_error),
                ("missing explicit lib", sdk, explicit / triplet, missing_lib_error),
                ("missing root", "", "", missing_root_error),
            ]
            if os.name != "nt":
                linked = sdk / "linked-vcpkg"
                linked.symlink_to(external, target_is_directory=True)
                cases.append(("external symlink", sdk, linked, outside_error))
                linked_sdk = root / "linked-sdk"
                linked_sdk.mkdir()
                (linked_sdk / "vcpkg-installed").symlink_to(external, target_is_directory=True)
                cases.append((
                    "external fallback", linked_sdk, "", "vcpkg prefix points outside the Windows SDK",
                ))

            for name, llvm_root, installed, expected in cases:
                with self.subTest(name=name):
                    result = subprocess.run(
                        [
                            "cmake", "-DKOVA_STATIC_TOOLCHAIN=ON",
                            f"-DVCPKG_INSTALLED_DIR={installed}", "-P", str(script),
                        ],
                        env={**os.environ, "LLVM_ROOT": str(llvm_root)},
                        capture_output=True, text=True, check=False,
                    )
                    if isinstance(expected, Path):
                        self.assertEqual(result.returncode, 0, result.stderr)
                        selected = result.stdout.strip().removeprefix("-- selected=")
                        self.assertEqual(Path(selected), (expected / triplet).resolve())
                    else:
                        self.assertNotEqual(result.returncode, 0, result.stdout)
                        self.assertIn(expected, " ".join(result.stderr.split()))

    def test_lockfile_and_fetcher_are_wired_across_workflows(self):
        lock = json.loads(TOOLCHAIN_SDK_LOCK.read_text(encoding="utf-8"))
        self.assertEqual(
            set(lock["targets"]),
            {"linux-x86_64", "linux-aarch64", "macos-arm64", "windows-x86_64"},
        )
        fetcher_text = FETCH_TOOLCHAIN_SDK.read_text(encoding="utf-8")
        for snippet in (
            "TARGET_ALIASES",
            "linux-x64",
            "linux-arm64",
            "windows-x64",
            "--verify-only",
            "--github-env",
            "OPENSSL_THREADS",
            "VCPKG_INSTALLED_DIR",
        ):
            self.assertIn(snippet, fetcher_text)
        for workflow_path in (CI_YML, NIGHTLY_YML, RELEASE_YML):
            workflow = workflow_path.read_text(encoding="utf-8")
            with self.subTest(workflow=workflow_path.name):
                self.assertNotIn("setup_windows_llvm.ps1", workflow)
        for workflow_path in (NIGHTLY_BUILD_YML, RELEASE_YML):
            workflow = workflow_path.read_text(encoding="utf-8")
            with self.subTest(workflow=workflow_path.name):
                self.assertIn(
                    'scripts/fetch_toolchain_sdk.py --target "$RELEASE_TARGET"',
                    workflow,
                )
                self.assertIn(
                    "scripts/fetch_toolchain_sdk.py --target macos-arm64",
                    workflow,
                )
                self.assertIn(
                    "scripts/fetch_toolchain_sdk.py --target windows-x86_64",
                    workflow,
                )
                self.assertNotIn("toolchain-sdk-v1", workflow)
                self.assertIn("zstd", workflow)

    def test_ci_windows_jobs_fetch_the_lockfile_sdk(self):
        workflow = CI_YML.read_text(encoding="utf-8")
        self.assertEqual(workflow.count("&windows-tools"), 1)
        self.assertIn("- *windows-tools", workflow)
        self.assertNotIn("setup_windows_llvm.ps1", workflow)
        self.assertIn(
            '--target windows-x86_64 --dest "$env:RUNNER_TEMP/kova-toolchain-sdk-windows-x86_64"',
            workflow,
        )


class SdkV3WindowsOpenSSLTests(unittest.TestCase):
    def test_sdk_lock_uses_v3_and_bundles_windows_static_openssl(self):
        lock = json.loads(TOOLCHAIN_SDK_LOCK.read_text(encoding="utf-8"))
        self.assertEqual(lock["tag"], "llvm-23.1.6-sdk-v3")
        required = lock["targets"]["windows-x86_64"]["required_artifacts"]
        self.assertIn(
            "vcpkg-installed/x64-windows-static/lib/libssl.lib",
            required,
        )
        self.assertIn(
            "vcpkg-installed/x64-windows-static/lib/libcrypto.lib",
            required,
        )

    def test_ci_windows_step_reuses_bundled_static_openssl(self):
        workflow = CI_YML.read_text(encoding="utf-8")
        start = workflow.index("      - name: Install static CRT OpenSSL")
        end = workflow.index("\n      - name: Install sccache", start)
        step = workflow[start:end]
        self.assertIn('$opensslRoot = Join-Path $env:VCPKG_INSTALLED_DIR "x64-windows-static"', step)
        for artifact in (
            '"lib/libssl.lib"',
            '"lib/libcrypto.lib"',
            '"include/openssl/ssl.h"',
        ):
            with self.subTest(artifact=artifact):
                self.assertIn(f"Join-Path $opensslRoot {artifact}", step)
        self.assertIn("Test-Path -LiteralPath $_ -PathType Leaf", step)
        self.assertIn("Bundled static OpenSSL found in the SDK", step)
        self.assertIn(
            '& "$env:VCPKG_INSTALLATION_ROOT/vcpkg.exe" install --classic openssl:x64-windows-static',
            step,
        )
        self.assertIn('"OPENSSL_ROOT_DIR=$opensslRoot" >> $env:GITHUB_ENV', step)
        self.assertIn("$opensslRoot.Replace('\\', '/')", step)


class GenBackendRspStaticTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.build = self.root / "build"
        self.sdk_lib = self.root / "sdk" / "lib"
        self.musl_lib = self.root / "musl" / "lib"
        (self.build / "CMakeFiles" / "kova-seed-boot.dir").mkdir(parents=True)
        self.sdk_lib.mkdir(parents=True)
        self.musl_lib.mkdir(parents=True)
        for archive in (
            "libLLVMCore.a", "liblldELF.a", "liblldWasm.a", "liblldCommon.a",
            "libc++.a", "libc++abi.a", "libunwind.a", "libz.a", "libzstd.a",
            "libclang_rt.builtins-x86_64.a",
        ):
            (self.sdk_lib / archive).write_bytes(b"!<arch>\n")
        (self.build / "libkova_llvm_bridge.a").write_bytes(b"!<arch>\n")
        (self.build / "libkova_rt.a").write_bytes(b"!<arch>\n")

    def write_link_txt(self, extra):
        link_txt = self.build / "CMakeFiles" / "kova-seed-boot.dir" / "link.txt"
        link_txt.write_text(
            f"/usr/bin/clang -static -Wl,-z,stack-size=8388608 -nostdlib++ "
            f"CMakeFiles/kova-seed-boot.dir/bootstrap/boot_from_bc.c.o "
            f"-o kova-seed-boot libkova_llvm_bridge.a libkova_rt.a "
            f"{self.sdk_lib}/liblldELF.a {self.sdk_lib}/libLLVMCore.a {extra}\n",
            encoding="utf-8",
        )

    @unittest.skipIf(sys.platform == "win32", "POSIX link.txt fixture")
    def test_macos_strips_executable_stack_size(self):
        for flag in ("-Wl,-stack_size,0x2000000", "-stack_size 0x2000000"):
            with self.subTest(flag=flag):
                self.write_link_txt(f"{flag} -lSystem")
                subprocess.run([sys.executable, "-B", str(GEN_RSP), str(self.build), "false"],
                               capture_output=True, check=True)
                rsp = (self.build / "keel_backend_libs.rsp").read_text(encoding="utf-8")
                self.assertNotIn("-stack_size", rsp)
                self.assertNotIn("0x2000000", rsp)
                self.assertIn("-lSystem", rsp)

    @unittest.skipIf(sys.platform == "win32", "POSIX link.txt fixture")
    def test_macos_static_cxx_visibility_reaches_embedded_linker(self):
        masks = ("__Z*", "___cxa_*", "___gxx_*")
        self.write_link_txt(" ".join(f"-Wl,-unexported_symbol,{mask}" for mask in masks))
        subprocess.run([sys.executable, "-B", str(GEN_RSP), str(self.build), "false",
                        "--static-toolchain", f"--llvm-lib-dir={self.sdk_lib}"],
                       capture_output=True, check=True)
        args = (self.build / "keel_backend_libs.rsp").read_text(encoding="utf-8").splitlines()
        self.assertEqual([arg for flag, arg in zip(args, args[1:]) if flag == "-unexported_symbol"],
                         list(masks))

    @unittest.skipIf(sys.platform == "win32", "POSIX link.txt fixture")
    def test_seed_udp_shims_are_omitted_from_production_link_inputs(self):
        self.write_link_txt("seed_udp_stubs.c.o bootstrap/seed_udp_stubs.c.obj keep.c.o")
        subprocess.run([sys.executable, "-B", str(GEN_RSP), str(self.build), "false"],
                       capture_output=True, check=True)
        args = (self.build / "keel_backend_libs.rsp").read_text(encoding="utf-8")
        self.assertIn("keep.c.o", args)
        self.assertNotIn("seed_udp_stubs", args)

    def test_linux_static_replaces_shared_libs_and_strips_rpath_and_stack_flag(self):
        if sys.platform == "win32":
            self.skipTest("POSIX link.txt fixture")
        (self.sdk_lib / "libzstd.so.1").write_bytes(b"shared")
        self.write_link_txt(f"-Wl,-rpath,/opt/homebrew/lib {self.sdk_lib}/libzstd.so.1 -lz")
        res = subprocess.run(
            [
                sys.executable, "-B", str(GEN_RSP), str(self.build), "false",
                "--static-toolchain", f"--llvm-lib-dir={self.sdk_lib}",
                f"--musl-sysroot={self.root / 'musl'}",
            ],
            capture_output=True, text=True, check=False,
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        rsp = (self.build / "keel_backend_libs.rsp").read_text(encoding="utf-8")
        self.assertNotIn(".so", rsp)
        self.assertNotIn(".dylib", rsp)
        self.assertNotIn("rpath", rsp)
        self.assertNotIn("stack-size", rsp)
        self.assertIn(str(self.sdk_lib / "libzstd.a"), rsp)
        self.assertIn(str(self.sdk_lib / "libz.a"), rsp)
        self.assertIn(str(self.sdk_lib / "libc++.a"), rsp)
        self.assertIn(str(self.sdk_lib / "libc++abi.a"), rsp)

    def test_static_mode_fails_closed_when_shared_dep_has_no_static_replacement(self):
        if sys.platform == "win32":
            self.skipTest("POSIX link.txt fixture")
        unreplaceable = self.root / "libmystery.so.2"
        unreplaceable.write_bytes(b"shared")
        self.write_link_txt(str(unreplaceable))
        res = subprocess.run(
            [
                sys.executable, "-B", str(GEN_RSP), str(self.build), "false",
                "--static-toolchain", f"--llvm-lib-dir={self.sdk_lib}",
            ],
            capture_output=True, text=True, check=False,
        )
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("forbids shared dependency", res.stderr)

    def test_windows_static_mode_rejects_dynamic_md_crt(self):
        sys.path.insert(0, str(ROOT / "scripts"))
        try:
            import gen_backend_rsp
            with patch.object(gen_backend_rsp.sys, "platform", "win32"):
                with self.assertRaisesRegex(ValueError, "MultiThreaded"):
                    gen_backend_rsp.host_libraries(
                        "cl", "MultiThreadedDLL", static_toolchain=True
                    )
                libs = gen_backend_rsp.host_libraries(
                    "cl", "MultiThreaded", static_toolchain=True
                )
                self.assertIn("libcpmt.lib", libs)
                self.assertNotIn("msvcprt.lib", libs)
        finally:
            sys.path.pop(0)

    def test_release_workflow_enforces_four_platform_static_gates(self):
        workflow = RELEASE_YML.read_text(encoding="utf-8")
        for required_snippet in (
            "scripts/fetch_toolchain_sdk.py --target \"$RELEASE_TARGET\"",
            "scripts/fetch_toolchain_sdk.py --target macos-arm64",
            "-DKOVA_STATIC_TOOLCHAIN=ON",
            "not a dynamic executable|statically linked",
            "GLIBC_|GLIBCXX_",
            "/usr/lib/libSystem.B.dylib",
            "dumpbin /dependents",
        ):
            self.assertIn(required_snippet, workflow)


@unittest.skipUnless(
    sys.platform.startswith("linux")
    and shutil.which("musl-gcc")
    and shutil.which("readelf")
    and shutil.which("ldd"),
    "Linux musl-gcc + readelf + ldd required for live static ELF audit",
)
class LiveMuslStaticElfAuditTests(unittest.TestCase):
    def test_musl_static_elf_has_zero_interp_zero_glibc_and_8mib_stack(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "probe.c"
            exe = Path(tmp) / "probe"
            src.write_text(
                "#include <stdio.h>\n"
                "int main(void) { puts(\"kova-static-ok\"); return 0; }\n",
                encoding="utf-8",
            )
            subprocess.run(
                ["musl-gcc", "-O2", "-static", "-Wl,-z,stack-size=8388608", str(src), "-o", str(exe)],
                check=True,
            )
            out = subprocess.check_output([str(exe)], text=True).strip()
            self.assertEqual(out, "kova-static-ok")

            ldd_res = subprocess.run(["ldd", str(exe)], capture_output=True, text=True, check=False)
            combined = ldd_res.stdout + ldd_res.stderr
            self.assertRegex(combined, r"not a dynamic executable|statically linked")

            phdrs = subprocess.check_output(["readelf", "-W", "-l", str(exe)], text=True)
            self.assertNotIn("INTERP", phdrs)
            stack_sizes = [
                int(line.split()[5], 16)
                for line in phdrs.splitlines()
                if line.strip().startswith("GNU_STACK")
            ]
            self.assertEqual(len(stack_sizes), 1)
            self.assertGreaterEqual(stack_sizes[0], 8388608)

            vers = subprocess.check_output(["readelf", "-W", "-V", str(exe)], text=True)
            self.assertNotIn("GLIBC_", vers)
            self.assertNotIn("GLIBCXX_", vers)


if __name__ == "__main__":
    unittest.main()
