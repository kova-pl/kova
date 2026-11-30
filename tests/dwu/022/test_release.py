"""Dependency-policy regression tests; no LLVM installation is needed."""

from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

from verify_link_map import verify


ROOT = Path(__file__).resolve().parents[3]
MODULE = ROOT / "cmake/llvm_release/targets.cmake"
KNOWN = {"AArch64", "ARM", "AMDGPU", "RISCV", "X86", "WebAssembly"}


class LinkMapTests(unittest.TestCase):
    def test_apple_gnu_and_msvc_maps(self):
        for text in (
            "[ 12] /sdk/libLLVMAArch64CodeGen.a(AArch64ISel.cpp.o)\n"
            "[ 13] /sdk/libLLVMWebAssemblyCodeGen.a(WebAssemblyISel.cpp.o)",
            "LOAD /sdk/libLLVMAArch64CodeGen.a\nLOAD /sdk/libLLVMWebAssemblyCodeGen.a",
            "0001:0000 symbol LLVMX86CodeGen:X86ISel.obj\n"
            "0001:0001 symbol LLVMWebAssemblyCodeGen:WebAssemblyISel.obj",
        ):
            host = "X86" if "LLVMX86" in text else "AArch64"
            with self.subTest(text=text):
                verify(text, {host, "WebAssembly"}, KNOWN)

    def test_foreign_and_shared_inputs_fail(self):
        valid = "libLLVMAArch64CodeGen.a(obj) libLLVMWebAssemblyCodeGen.a(obj)"
        for extra in ("libLLVMARMDesc.a(obj)", "libLLVMRISCVInfo.a(obj)",
                      "libLLVM.23.dylib", "libLLVM-23.so", "LLVM.dll",
                      "libLLVM.a", "liblldMachO.dylib"):
            with self.subTest(extra=extra), self.assertRaises(ValueError):
                verify(valid + " " + extra, {"AArch64", "WebAssembly"}, KNOWN)

    def test_incomplete_and_empty_maps_fail(self):
        for text in ("", "# Object files:", "libLLVMAArch64CodeGen.a(obj)",
                     "libLLVMAArch64Info.a(obj) libLLVMWebAssemblyInfo.a(obj)"):
            with self.subTest(text=text), self.assertRaises(ValueError):
                verify(text, {"AArch64", "WebAssembly"}, KNOWN)

    def test_cli_rejects_missing_map(self):
        result = subprocess.run(
            [sys.executable, "-B", str(Path(__file__).with_name("verify_link_map.py")),
             str(Path(tempfile.gettempdir()) / "dwu-022-missing" / "compiler.map"),
             "--allowed", "X86,WebAssembly", "--known", ",".join(KNOWN)],
            capture_output=True, text=True,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("compiler.map:", result.stderr)


@unittest.skipUnless(shutil.which("cmake"), "CMake is required")
class CMakePolicyTests(unittest.TestCase):
    def setUp(self):
        self.scratch = tempfile.TemporaryDirectory(prefix="dwu-022-policy-")
        self.addCleanup(self.scratch.cleanup)
        self.source = Path(self.scratch.name) / "source"
        self.build = Path(self.scratch.name) / "build"
        self.source.mkdir()

    def configure(self, body, *, release=False):
        (self.source / "CMakeLists.txt").write_text(
            'cmake_minimum_required(VERSION 3.20)\nproject(keelc LANGUAGES C)\n'
            f'include("{MODULE.as_posix()}")\n' + body,
            encoding="utf-8",
        )
        return subprocess.run(
            ["cmake", "-S", str(self.source), "-B", str(self.build),
             "-DCMAKE_BUILD_TYPE=" + ("Release" if release else "Debug")],
            capture_output=True, text=True,
        )

    def test_supported_hosts_and_apple_architecture_override(self):
        for processor, family in (("AMD64", "X86"), ("x86_64", "X86"),
                                  ("arm64", "AArch64"), ("aarch64", "AArch64")):
            result = self.configure(f'''
set(APPLE FALSE)
set(CMAKE_SYSTEM_PROCESSOR {processor})
keel_llvm_release_families(families)
if(NOT families STREQUAL "{family};WebAssembly")
    message(FATAL_ERROR "unexpected families: ${{families}}")
endif()
''')
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        result = self.configure('''
set(APPLE TRUE)
set(CMAKE_SYSTEM_PROCESSOR x86_64)
set(CMAKE_OSX_ARCHITECTURES arm64)
keel_llvm_release_families(families)
if(NOT families STREQUAL "AArch64;WebAssembly")
    message(FATAL_ERROR "architecture override ignored")
endif()
''')
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_universal_and_unknown_hosts_fail(self):
        for setup in ('set(APPLE TRUE)\nset(CMAKE_OSX_ARCHITECTURES "arm64;x86_64")',
                      'set(APPLE FALSE)\nset(CMAKE_SYSTEM_PROCESSOR mystery)'):
            result = self.configure(setup + "\nkeel_llvm_release_families(families)\n")
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("host architecture", result.stderr)

    def test_missing_wasm_and_all_target_dependencies_fail(self):
        for inventory, message in (("X86", "missing target WebAssembly"),
                                   ("X86;WebAssembly;RISCV", "includes RISCV")):
            result = self.configure(
                f'set(LLVM_TARGETS_TO_BUILD "{inventory}")\n'
                'keel_llvm_release_check_dependencies("X86;WebAssembly")\n')
            self.assertNotEqual(result.returncode, 0)
            self.assertIn(message, result.stderr)

    def test_transitive_shared_llvm_fails(self):
        result = self.configure('''
add_library(LLVM SHARED IMPORTED)
add_library(lldCommon STATIC IMPORTED)
set_property(TARGET lldCommon PROPERTY INTERFACE_LINK_LIBRARIES "$<LINK_ONLY:LLVM>")
keel_llvm_release_check_static(lldCommon)
''')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("LLVM is SHARED_LIBRARY", result.stderr)

    def test_release_replaces_stale_links_and_generates_a_real_map(self):
        # Small native archives exercise CMake's actual static-link propagation
        # and map flags, independently of the host-provided LLVM toolchain.
        (self.source / "bootstrap").mkdir()
        (self.source / "bootstrap/boot_from_kir.c").write_text(
            "int host(void); int wasm(void); int main(void) { return host() + wasm(); }\n")
        (self.source / "host.c").write_text("int host(void) { return 0; }\n")
        (self.source / "wasm.c").write_text("int wasm(void) { return 0; }\n")
        (self.source / "empty.c").write_text("int unused(void) { return 0; }\n")
        result = self.configure(f'''
enable_testing()
find_package(Python3 REQUIRED COMPONENTS Interpreter)
keel_llvm_release_families(families)
list(GET families 0 host)
set(LLVM_NATIVE_ARCH "${{host}}")
set(LLVM_TARGETS_TO_BUILD "${{families}}")
set(LLVM_ALL_TARGETS "AArch64;X86;WebAssembly;ARM;RISCV")
set(_keel_public_exe "${{CMAKE_BINARY_DIR}}/keelc")
add_library(LLVM${{host}}CodeGen STATIC host.c)
add_library(LLVMWebAssemblyCodeGen STATIC wasm.c)
foreach(lib IN ITEMS LLVMCore lldMachO lldELF lldCOFF lldWasm lldCommon
                     keel_codegen keel_host_driver preserved)
    add_library(${{lib}} STATIC empty.c)
endforeach()
add_library(LLVM SHARED IMPORTED)
set_target_properties(LLVM PROPERTIES IMPORTED_LOCATION "/unusable/libLLVM.dylib")
target_link_libraries(keel_codegen PRIVATE preserved LLVM)
target_link_libraries(keel_host_driver PUBLIC keel_codegen)
function(llvm_map_components_to_libnames output)
    set(${{output}} LLVMCore LLVM${{host}}CodeGen LLVMWebAssemblyCodeGen PARENT_SCOPE)
endfunction()
set(KEEL_LLVM_TARGETS "ARM;RISCV" CACHE STRING "stale selection")
function(check_replacement)
    get_target_property(links keel_codegen LINK_LIBRARIES)
    get_target_property(interface keel_codegen INTERFACE_LINK_LIBRARIES)
    if(NOT "preserved" IN_LIST links OR "LLVM" IN_LIST links
       OR "$<LINK_ONLY:LLVM>" IN_LIST interface)
        message(FATAL_ERROR "Release links were not replaced: ${{links}} / ${{interface}}")
    endif()
endfunction()
cmake_language(DEFER CALL check_replacement)
''', release=True)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        result = subprocess.run(["cmake", "--build", str(self.build), "--parallel", "2"],
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        result = subprocess.run(["ctest", "--test-dir", str(self.build),
                                 "-R", "^keelc_llvm_release_link_map$", "--output-on-failure"],
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("100% tests passed", result.stdout)


if __name__ == "__main__":
    unittest.main()
