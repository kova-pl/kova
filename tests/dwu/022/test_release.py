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
            "[ 13] /sdk/libLLVMWebAssemblyCodeGen.a(WebAssemblyISel.cpp.o)\n"
            "0x100AC3C00\t0x00000027\t[  1] literal string: checked KIR arithmetic requires LLVM: \n",
            "LOAD /sdk/libLLVMAArch64CodeGen.a\nLOAD /sdk/libLLVMWebAssemblyCodeGen.a\n"
            "fa725c 2fa725c fc 1 llvm::InitLLVM::InitLLVM(int&, char const**&, bool, bool)\n",
            "0001:0000 symbol 0000000140001000 f LLVMX86CodeGen:X86ISel.obj\n"
            "0001:0001 symbol 0000000140001001 f LLVMWebAssemblyCodeGen:WebAssemblyISel.obj",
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

    def test_coff_lib_object_column_rejects_monolithic_and_foreign_inputs(self):
        valid = ("0001:0000 symbol 0000000140001000 f LLVMX86CodeGen:X86ISel.obj\n"
                 "0001:0001 symbol 0000000140001001 f LLVMWebAssemblyCodeGen:WebAssemblyISel.obj\n")
        for library, message in (("LLVM", "monolithic LLVM"),
                                 ("LLVM-23", "monolithic LLVM"),
                                 ("LLVMRISCVCodeGen", "foreign LLVM target families: RISCV")):
            with self.subTest(library=library), self.assertRaisesRegex(ValueError, message):
                verify(valid + f"0001:0002 symbol 0000000140001002 f {library}:fixture.obj",
                       {"X86", "WebAssembly"}, KNOWN)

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

    def configure(self, body, *, release=False, preamble="", policy=True):
        include = f'include("{MODULE.as_posix()}")\n' if policy else ""
        (self.source / "CMakeLists.txt").write_text(
            'cmake_minimum_required(VERSION 3.20)\nproject(kova LANGUAGES C)\n'
            + preamble + include + body,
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

    def release_fixture(self, *, foreign=False):
        # Model the root's response extraction and Stage-1 self-link with real
        # native archives. Only the Stage-1 entry references stage1_only.c.
        (self.source / "bootstrap").mkdir()
        (self.source / "bootstrap/boot_from_kir.c").write_text(
            "int host(void); int wasm(void); int main(void) { return host() + wasm(); }\n")
        (self.source / "stage1.c").write_text(
            "int host(void); int wasm(void); int stage1_only(void);\n"
            "int main(void) { return host() + wasm() + stage1_only(); }\n")
        (self.source / "stage1_only.c").write_text("int stage1_only(void) { return 0; }\n")
        (self.source / "host.c").write_text("int host(void) { return 0; }\n")
        (self.source / "wasm.c").write_text("int wasm(void) { return 0; }\n")
        (self.source / "empty.c").write_text("int unused(void) { return 0; }\n")
        stage1_library = "LLVMRISCVCodeGen" if foreign else "stage1_only"
        return fr'''
enable_testing()
find_package(Python3 REQUIRED COMPONENTS Interpreter)
keel_llvm_release_families(families)
list(GET families 0 host)
set(LLVM_NATIVE_ARCH "${{host}}")
set(LLVM_TARGETS_TO_BUILD "${{families}}")
set(LLVM_ALL_TARGETS "AArch64;X86;WebAssembly;ARM;RISCV")
set(_keel_public_exe "${{CMAKE_BINARY_DIR}}/kova${{CMAKE_EXECUTABLE_SUFFIX}}")
add_library(LLVM${{host}}CodeGen STATIC host.c)
add_library(LLVMWebAssemblyCodeGen STATIC wasm.c)
add_library({stage1_library} STATIC stage1_only.c)
foreach(lib IN ITEMS LLVMCore lldMachO lldELF lldCOFF lldWasm lldCommon
                     keel_llvm_bridge preserved)
    add_library(${{lib}} STATIC empty.c)
endforeach()
add_library(LLVM SHARED IMPORTED)
set_target_properties(LLVM PROPERTIES IMPORTED_LOCATION "/unusable/libLLVM.dylib")
target_link_libraries(keel_llvm_bridge PRIVATE preserved LLVM)
target_link_libraries(preserved INTERFACE {stage1_library})
function(llvm_map_components_to_libnames output)
    foreach(component IN LISTS ARGN)
        if(component IN_LIST LLVM_ALL_TARGETS AND NOT component IN_LIST LLVM_TARGETS_TO_BUILD)
            message(FATAL_ERROR "component missing from migrated LLVM: ${{component}}")
        endif()
    endforeach()
    set(${{output}} LLVMCore LLVM${{host}}CodeGen LLVMWebAssemblyCodeGen PARENT_SCOPE)
endfunction()
set(KEEL_LLVM_TARGETS "${{LLVM_TARGETS_TO_BUILD}}" CACHE STRING "root selection")
# Like the real root, map the cached targets before deferred configuration.
llvm_map_components_to_libnames(root_libraries core ${{KEEL_LLVM_TARGETS}})
if(NOT KEEL_LLVM_TARGETS STREQUAL families)
    message(FATAL_ERROR "Release cache was not replaced before the root mapping")
endif()
add_executable(kova-seed-boot bootstrap/boot_from_kir.c)
target_link_libraries(kova-seed-boot PRIVATE keel_llvm_bridge)
set(_keel_backend_rsp "${{CMAKE_BINARY_DIR}}/keel_backend_libs.rsp")
set(_keel_stage1_exe "${{CMAKE_BINARY_DIR}}/stage1-bin/kova${{CMAKE_EXECUTABLE_SUFFIX}}")
file(GENERATE OUTPUT "${{CMAKE_BINARY_DIR}}/inputs-$<CONFIG>.rsp" CONTENT
    "\"$<TARGET_FILE:LLVM${{host}}CodeGen>\"\n\"$<TARGET_FILE:LLVMWebAssemblyCodeGen>\"\n\"$<TARGET_FILE:{stage1_library}>\"\n")
add_custom_command(OUTPUT "${{_keel_backend_rsp}}"
    COMMAND "${{CMAKE_COMMAND}}" -E copy "${{CMAKE_BINARY_DIR}}/inputs-$<CONFIG>.rsp" "${{_keel_backend_rsp}}"
    DEPENDS kova-seed-boot "${{CMAKE_BINARY_DIR}}/inputs-$<CONFIG>.rsp" VERBATIM)
add_custom_target(backend-rsp DEPENDS "${{_keel_backend_rsp}}")
add_executable(stage1-link stage1.c)
if(MSVC)
    target_link_options(stage1-link PRIVATE "@${{_keel_backend_rsp}}")
else()
    # Put the archives after stage1.c.o for GNU ld's left-to-right scan.
    # Keep @ expansion in the linker; Clang expands -Xlinker @file itself.
    # CMake emits the flag verbatim, so quote the response-file path here.
    target_link_libraries(stage1-link PRIVATE "-Wl,@\"${{_keel_backend_rsp}}\"")
endif()
set_property(TARGET stage1-link APPEND PROPERTY LINK_DEPENDS "${{_keel_backend_rsp}}")
add_dependencies(stage1-link backend-rsp)
add_custom_command(OUTPUT "${{_keel_stage1_exe}}"
    COMMAND "${{CMAKE_COMMAND}}" -E make_directory "${{CMAKE_BINARY_DIR}}/stage1-bin"
    COMMAND "${{CMAKE_COMMAND}}" -E copy "$<TARGET_FILE:stage1-link>" "${{_keel_stage1_exe}}"
    DEPENDS stage1-link "${{_keel_backend_rsp}}" VERBATIM)
add_custom_target(kova ALL
    COMMAND "${{CMAKE_COMMAND}}" -E copy "${{_keel_stage1_exe}}" "${{_keel_public_exe}}"
    DEPENDS "${{_keel_stage1_exe}}" VERBATIM)
function(check_replacement)
    get_target_property(links keel_llvm_bridge LINK_LIBRARIES)
    get_target_property(interface keel_llvm_bridge INTERFACE_LINK_LIBRARIES)
    if(NOT "preserved" IN_LIST links OR "LLVM" IN_LIST links
       OR "$<LINK_ONLY:LLVM>" IN_LIST interface)
        message(FATAL_ERROR "Release links were not replaced: ${{links}} / ${{interface}}")
    endif()
endfunction()
cmake_language(DEFER CALL check_replacement)
'''

    def build_release(self, body, *, preamble=""):
        result = self.configure(body, release=True, preamble=preamble)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        result = subprocess.run(
            ["cmake", "--build", str(self.build), "--config", "Release", "--parallel", "2"],
            capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def check_map(self):
        return subprocess.run(
            ["ctest", "--test-dir", str(self.build), "-C", "Release",
             "-R", "^kova_llvm_release_link_map$", "--output-on-failure"],
            capture_output=True, text=True)

    def test_release_replaces_stale_links_and_maps_published_stage1(self):
        # Exercise response-file quoting even when TMPDIR has no spaces.
        self.build = self.build.with_name("build with spaces")
        self.build_release(self.release_fixture())
        result = self.check_map()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("100% tests passed", result.stdout)
        map_path = self.build / "llvm-release/Release/compiler.map"
        snapshot = map_path.read_text()
        self.assertIn("stage1_only", snapshot)
        self.assertNotIn("boot_from_kir", snapshot)
        # Further consumers of the response file cannot overwrite the audit.
        (map_path.parent / "self-link.map").write_text("later self-link\n")
        result = self.check_map()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(map_path.read_text(), snapshot)

    def test_map_rejects_foreign_archive_pulled_only_by_stage1(self):
        self.build_release(self.release_fixture(foreign=True))
        result = self.check_map()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("foreign LLVM target families: RISCV", result.stdout + result.stderr)

    def test_existing_release_cache_migrates_before_root_component_mapping(self):
        result = self.configure(
            'set(KEEL_LLVM_TARGETS "AArch64;X86;WebAssembly" CACHE STRING "old LLVM")\n',
            release=True, policy=False)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.build_release(self.release_fixture(), preamble=
                           'set(CMAKE_SYSTEM_PROCESSOR arm64)\n'
                           'if(APPLE)\nset(CMAKE_OSX_ARCHITECTURES arm64)\nendif()\n')
        cache = (self.build / "CMakeCache.txt").read_text()
        self.assertIn("KEEL_LLVM_TARGETS:STRING=AArch64;WebAssembly\n", cache)
        result = self.check_map()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


if __name__ == "__main__":
    unittest.main()
