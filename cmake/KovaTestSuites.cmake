# verify_cmd: cmake -S . -B /tmp/kova-verify -G Ninja -DCMAKE_BUILD_TYPE=Release && cmake --build /tmp/kova-verify --target kova && ctest --test-dir /tmp/kova-verify -N -R '^kova_llvm_bridge_abi_tests$'

add_test(NAME kova_bmc_model_v1
    COMMAND "${Python3_EXECUTABLE}" -B "${CMAKE_CURRENT_SOURCE_DIR}/tests/test_kov1922_bmc_model.py")
add_test(NAME kova_kov1923_small_domain_enum
    COMMAND "${Python3_EXECUTABLE}" -B "${CMAKE_CURRENT_SOURCE_DIR}/tests/test_kov1923_small_domain_enum.py")
set_tests_properties(kova_kov1923_small_domain_enum PROPERTIES TIMEOUT 60)

# Generated fixtures keep the BC-04 rejection contract beside its CTest entry.
# Check the diagnostic as well as the exit code so unrelated failures cannot pass.
file(WRITE "${CMAKE_CURRENT_BINARY_DIR}/bc04_rejections.py" [=[
import json
import pathlib
import subprocess
import sys
import tempfile

cases = [
    ("lossy_integer_to", "let n: i16 = 128; let x = n.to[i8]()", "is not lossless"),
    ("signed_to_unsigned", "let n: i8 = 1; let x = n.to[u16]()", "is not lossless"),
    ("unsigned_to_signed", "let n: u8 = 1; let x = n.to[i8]()", "is not lossless"),
    ("integer_float_precision", "let n: i32 = 1; let x = n.to[f32]()", "is not lossless"),
    ("float_to_integer", "let x = 1.0.to[i64]()", "is not lossless"),
    ("float_narrowing", "let x = 1.0.to[f32]()", "is not lossless"),
    ("truncate_widening", "let n: u8 = 1; let x = n.truncate[u16]()", "narrower"),
    ("truncate_same_width", "let x = 1.truncate[u64]()", "narrower"),
    ("truncate_float", "let x = 1.0.truncate[u8]()", "integer target"),
    ("bitcast_width", "let x = 1.bitcast[u8]()", "same width"),
    ("bitcast_float", "let x = 1.0.bitcast[u64]()", "integer source"),
    ("nonnumeric", 'let x = "hello".try_to[u64]()', "numeric source"),
    ("pointer_target", "let x = 1.to[*u8]()", "pointer conversions"),
    ("missing_target", "let x = 1.to()", "one target type"),
    ("extra_target", "let x = 1.to[u8, u16]()", "one target type"),
    ("extra_value", "let x = 1.to[i64](2)", "one source value"),
    ("argument_overflow", "fn byte(n: u8) {} fn bad() { byte(256) }", "out of range for u8"),
    ("argument_negative", "fn byte(n: u8) {} fn bad() { byte(-1) }", "out of range for u8"),
    ("signed_argument", "fn byte(n: i8) {} fn bad() { byte(-129) }", "out of range for i8"),
    ("generic_argument", "fn byte[T](n: T) {} fn bad() { byte[u8](256) }", "out of range for u8"),
    ("inferred_argument", "fn same[T](a: T, b: T) {} fn bad() { let b: u8 = 1; same(256, b) }", "out of range for u8"),
    ("u128_overflow", "let x: u128 = 340282366920938463463374607431768211456", "out of range for u128"),
    ("i128_overflow", "let x: i128 = 170141183460469231731687303715884105728", "out of range for i128"),
    ("i128_underflow", "let x: i128 = -170141183460469231731687303715884105729", "out of range for i128"),
]
with tempfile.TemporaryDirectory(prefix="keel-bc04-") as directory:
    expected = {}
    for name, body, diagnostic in cases:
        source = pathlib.Path(directory) / (name + ".kova")
        declarations = body.startswith("fn ")
        source.write_text("package bc04.reject\n" + (body if declarations else "fn bad() { " + body + " }") + "\n")
        expected[source.name] = diagnostic
    result = subprocess.run(
        [sys.argv[1], "check", "--format=json", *(str(pathlib.Path(directory) / name) for name in expected)],
        text=True, capture_output=True,
    )
    assert result.returncode == 1, (result.returncode, result.stdout, result.stderr)
    report = json.loads(result.stdout)
    targets = {pathlib.Path(target["path"]).name: target for target in report["targets"]}
    assert report["checked"] == report["failed"] == len(expected) and targets.keys() == expected.keys(), report
    for name, diagnostic in expected.items():
        target = targets[name]
        assert target["status"] == "fail" and any(
            item["severity"] == "error" and item["code"] == "E0202" and diagnostic in item["message"]
            for item in target["diagnostics"]
        ), target
    source = pathlib.Path(directory) / "target_width.kova"
    source.write_text("fn byte(n: usize) {} fn bad() { byte(4294967296) }\n")
    result = subprocess.run([sys.argv[1], "check", str(source), "--target=wasm32-unknown-unknown"], text=True, capture_output=True)
    output = result.stdout + result.stderr
    assert result.returncode == 1 and "out of range for usize" in output, output
]=])
add_test(NAME kova_eq_cmp_hash_baseline COMMAND "${Python3_EXECUTABLE}"
    "${CMAKE_SOURCE_DIR}/tests/kov2054/baseline.py" "${_keel_public_exe}")
set_tests_properties(kova_eq_cmp_hash_baseline PROPERTIES TIMEOUT 180 ENVIRONMENT "KEEL_FRONTEND_CACHE=0")
add_test(NAME kova_eq_cmp_hash_traits COMMAND ${Python3_EXECUTABLE} ${CMAKE_SOURCE_DIR}/tests/kov2055/traits.py ${_keel_public_exe})
set_tests_properties(kova_eq_cmp_hash_traits PROPERTIES TIMEOUT 180 ENVIRONMENT "KEEL_FRONTEND_CACHE=0")
add_test(NAME kova_kov2057_hash_stream COMMAND "${_keel_public_exe}" test
    "${CMAKE_SOURCE_DIR}/tests/kov2057/derive_hash.kova")
set_tests_properties(kova_kov2057_hash_stream PROPERTIES TIMEOUT 180 ENVIRONMENT "KEEL_FRONTEND_CACHE=0")

add_test(NAME kova_eq_cmp_hash_derives
    COMMAND "${Python3_EXECUTABLE}" -B
        "${CMAKE_CURRENT_SOURCE_DIR}/tests/kov2057/derive.py"
        "${_keel_public_exe}")
set_tests_properties(kova_eq_cmp_hash_derives PROPERTIES
    TIMEOUT 300 ENVIRONMENT "KEEL_FRONTEND_CACHE=0")

add_test(NAME kova_bc04_numeric_rejections COMMAND "${Python3_EXECUTABLE}"
    "${CMAKE_CURRENT_BINARY_DIR}/bc04_rejections.py" "${_keel_public_exe}")
# These intentional failures cannot publish a check snapshot.
set_tests_properties(kova_bc04_numeric_rejections PROPERTIES TIMEOUT 120
    ENVIRONMENT "KEEL_FRONTEND_CACHE=0")

add_test(NAME kova_kov2067_default_sources
    COMMAND "${Python3_EXECUTABLE}" "${CMAKE_SOURCE_DIR}/tests/cli/test_kov2067.py" "${_keel_public_exe}")
set_tests_properties(kova_kov2067_default_sources PROPERTIES
    WORKING_DIRECTORY "${CMAKE_SOURCE_DIR}" TIMEOUT 240 ENVIRONMENT "KEEL_FRONTEND_CACHE=0")
add_test(NAME kova_kov2066_complete_construction
    COMMAND "${Python3_EXECUTABLE}" "${CMAKE_SOURCE_DIR}/tests/cli/test_kov2066.py" "${_keel_public_exe}")
set_tests_properties(kova_kov2066_complete_construction PROPERTIES
    WORKING_DIRECTORY "${CMAKE_SOURCE_DIR}" TIMEOUT 180 ENVIRONMENT "KEEL_FRONTEND_CACHE=0")
add_test(NAME kova_kov2065_construction_storage
    COMMAND "${Python3_EXECUTABLE}" "${CMAKE_SOURCE_DIR}/tests/cli/test_kov2065.py" "${_keel_public_exe}")
set_tests_properties(kova_kov2065_construction_storage PROPERTIES
    TIMEOUT 180 ENVIRONMENT "KEEL_FRONTEND_CACHE=0")

# Build the O0 Stage-2 compiler once so CTest can check its diagnostics and
# codegen directly. verify_bootstrap.sh covers the full Stage-2/Stage-3 fixed point.
if(KEEL_CACHE_STAGE1_OBJECTS)
    keel_link_stage1("${_keel_scalar_stage2}" kova-stage2 CGU_ARCHIVE LINK_RUNTIME_CORE
        ENV
            "KOVA_KEEP_SELF_LINK_ARCHIVE=1" "KEEL_CGU_COUNT=${KOVA_BOOTSTRAP_CGU_COUNT}" "KEEL_CGU_JOBS=1"
        COMPILE "${_keel_public_exe}" build "${_keel_stage1_entry}"
            --self-link --opt=0
        DEPENDS ${_keel_self_hosted_compiler_deps})
else()
keel_depfile_args("${_keel_scalar_stage2}.d")
add_custom_command(
    OUTPUT "${_keel_scalar_stage2}"
    COMMAND "${CMAKE_COMMAND}" -E make_directory "${_keel_scalar_stage2_dir}"
    COMMAND ${_keel_stage1_bootstrap_env} "KEEL_CGU_COUNT=${KOVA_BOOTSTRAP_CGU_COUNT}"
        "${_keel_public_exe}" build "${_keel_stage1_entry}"
        -o "${_keel_scalar_stage2}" --self-link --opt=0 ${depfile_arg}
    ${_keel_stage2_rewrite}
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    DEPENDS ${_keel_self_hosted_compiler_deps} kova_rt_core ${_keel_stage2_source_deps}
        "${_keel_backend_rsp}" ${_keel_prebuilt_backend_inputs}
    ${depfile_keyword}
    JOB_POOL keel_stage1_compile
    VERBATIM
    COMMENT "Building the O0 Stage-2 compiler for scalar diagnostics"
)
endif()
if(KEEL_SHARED_LLVM_BRIDGE)
    keel_stage_shared_bridge(_keel_stage2_dll "${_keel_scalar_stage2_dir}")
endif()
add_custom_target(kova_scalar_diagnostics_stage2 ALL DEPENDS "${_keel_scalar_stage2}" ${_keel_stage2_dll})

# Exercise String arguments across the instruction-selector fallback boundary.
file(WRITE "${CMAKE_CURRENT_BINARY_DIR}/scalar_diagnostics.py" [=[
import json
import os
import pathlib
import subprocess
import sys
import tempfile

compilers = [pathlib.Path(path).resolve() for path in sys.argv[1:3]]
root = pathlib.Path(sys.argv[3]).resolve()
environment = {**os.environ, "KEEL_BACKEND_RSP": sys.argv[4], "KEEL_CGU_COUNT": sys.argv[5]}
message = "integer literal is out of range for u8"


def run(*args):
    return subprocess.run(args, cwd=root, env=environment, text=True,
                          capture_output=True, timeout=60)


def check_diagnostic(executable, source):
    for mode in ("--format=json", "--emit-sema-json"):
        result = run(executable, "check", source, mode)
        assert result.returncode == 1, (
            executable, mode, f"{result.returncode:#x}", result.stdout, result.stderr)
        diagnostics = json.loads(result.stdout)["diagnostics"]
        assert diagnostics and all(d["code"] and d["message"] for d in diagnostics), (executable, diagnostics)
        diagnostic, = diagnostics
        assert (diagnostic["code"], diagnostic["message"], diagnostic["severity"]) == (
            "E0202", message, "error"), (executable, diagnostic)
    result = run(executable, "check", source)
    assert result.returncode == 1 and "error[E0202]: " + message in result.stderr, (
        executable, result.stdout, result.stderr)
    print(f"{executable.name}: E0202: {message}", flush=True)


with tempfile.TemporaryDirectory(prefix="keel-scalar-diagnostics-") as directory:
    work = pathlib.Path(directory)
    environment["TMPDIR"] = directory
    # The String metadata straddles the register/stack boundary. The checked
    # u128 multiplication forces LLVM's O0 GlobalISel to fall back on Darwin.
    abi = work / "string_abi.kova"
    abi.write_text('''fn diagnostic(st: i64, pos: i64, ty: i64, negative: bool,
    code: String, message: String, value: u128) {
    let scaled = value * 10
    if scaled == 20 { println(code + ": " + message) }
}
fn main() {
    diagnostic(0, 0, 9, false, "E0202", "integer literal is out of range for u8", 2)
}
''')
    source = work / "overflow.kova"
    source.write_text("package scalar_diagnostics\nfn byte(n: u8) {}\nfn bad() { byte(256) }\n")
    for compiler in compilers:
        check_diagnostic(compiler, source)
        for optimization in (0, 2, 3):
            executable = work / (f"{compiler.stem}-string-abi-{optimization}" + compiler.suffix)
            result = run(compiler, "build", abi, "-o", executable, f"--opt={optimization}")
            assert result.returncode == 0, (compiler, optimization, result.stdout, result.stderr)
            result = run(executable)
            assert result.returncode == 0 and result.stdout == "E0202: " + message + "\n", (
                compiler, optimization, result.stdout, result.stderr)
]=])
add_test(NAME kova_scalar_diagnostics COMMAND "${Python3_EXECUTABLE}"
    "${CMAKE_CURRENT_BINARY_DIR}/scalar_diagnostics.py" "${_keel_public_exe}" "${_keel_scalar_stage2}"
    "${CMAKE_CURRENT_SOURCE_DIR}" "${_keel_backend_rsp}" "${KOVA_BOOTSTRAP_CGU_COUNT}")
set_tests_properties(kova_scalar_diagnostics PROPERTIES TIMEOUT 90
    ENVIRONMENT "${_keel_library_conformance_env}")

keel_source_path(_keel_bc04_provenance_test "${CMAKE_CURRENT_SOURCE_DIR}/tests/issues/bc04_provenance_test")
add_test(NAME kova_bc04_provenance COMMAND "${_keel_public_exe}" test
    "${_keel_bc04_provenance_test}")
set_tests_properties(kova_bc04_provenance PROPERTIES TIMEOUT 120)

file(WRITE "${CMAKE_CURRENT_BINARY_DIR}/bc04_provenance_rejections.py" [=[
import json
import pathlib
import re
import subprocess
import sys
import tempfile

cases = [
    ("cast_unsafe", "fn bad(p: *const u8) { let x = p.ptr_cast[*const u32]() }", "E0223", "requires an unsafe block"),
    ("builtin_cast_unsafe", "fn bad(p: *const u8) { let x = builtin.ptr_cast[*const u32](p) }", "E0223", "requires an unsafe block"),
    ("from_addr_unsafe", "fn bad(a: usize) { let x = ptr.from_addr[*const u8](a) }", "E0223", "requires an unsafe block"),
    ("read_unsafe", "fn bad(p: *const u8) -> u8 { return *p }", "E0223", "dereference requires an unsafe block"),
    ("write_unsafe", "fn bad(p: *mut u8) { *p = 1 }", "E0223", "dereference requires an unsafe block"),
    ("write_readonly", "fn bad(p: *const u8) { unsafe { *p = 1 } }", "E0203", "read-only raw pointer"),
    ("bitcast_pointer_source", "fn bad(p: *const u8) { let x = unsafe { p.bitcast[usize]() } }", "E0202", "integer source and target"),
    ("bitcast_pointer_target", "fn bad(a: usize) { let x = unsafe { a.bitcast[*const u8]() } }", "E0202", "integer source and target"),
    ("bitcast_pointers", "fn bad(p: *const u8) { let x = unsafe { p.bitcast[*const u32]() } }", "E0202", "integer source and target"),
    ("cast_integer_source", "fn bad(a: usize) { let x = unsafe { a.ptr_cast[*const u8]() } }", "E0202", "raw pointer source and target"),
    ("cast_integer_target", "fn bad(p: *const u8) { let x = unsafe { p.ptr_cast[usize]() } }", "E0202", "raw pointer source and target"),
    ("cast_missing_target", "fn bad(p: *const u8) { let x = unsafe { p.ptr_cast() } }", "E0202", "one raw pointer target type"),
    ("cast_extra_target", "fn bad(p: *const u8) { let x = unsafe { p.ptr_cast[*const u8, *const u32]() } }", "E0202", "one raw pointer target type"),
    ("cast_extra_source", "fn bad(p: *const u8) { let x = unsafe { p.ptr_cast[*const u8](p) } }", "E0202", "one source value"),
    ("addr_integer", "fn bad(a: usize) { let x = a.addr() }", "E0202", "raw pointer source"),
    ("addr_target", "fn bad(p: *const u8) { let x = p.addr[usize]() }", "E0202", "no target types"),
    ("addr_extra_source", "fn bad(p: *const u8) { let x = p.addr(p) }", "E0202", "one source value"),
    ("from_addr_signed", "fn bad(a: isize) { let x = unsafe { ptr.from_addr[*const u8](a) } }", "E0202", "usize"),
    ("from_addr_float", "fn bad(a: f64) { let x = unsafe { ptr.from_addr[*const u8](a) } }", "E0202", "usize"),
    ("from_addr_pointer", "fn bad(p: *const u8) { let x = unsafe { ptr.from_addr[*const u8](p) } }", "E0202", "usize"),
    ("from_addr_integer_target", "fn bad(a: usize) { let x = unsafe { ptr.from_addr[usize](a) } }", "E0202", "raw pointer target"),
    ("from_addr_missing_target", "fn bad(a: usize) { let x = unsafe { ptr.from_addr(a) } }", "E0202", "one raw pointer target type"),
    ("from_addr_missing_source", "fn bad() { let x = unsafe { ptr.from_addr[*const u8]() } }", "E0202", "one source value"),
]
with tempfile.TemporaryDirectory(prefix="keel-bc04-provenance-") as directory:
    expected = {}
    for name, body, code, diagnostic in cases:
        source = pathlib.Path(directory) / (name + ".kova")
        source.write_text("package bc04.provenance.reject\n" + body + "\n")
        expected[source.name] = (code, diagnostic)
    result = subprocess.run(
        [sys.argv[1], "check", "--format=json", *(str(pathlib.Path(directory) / name) for name in expected)],
        text=True, capture_output=True,
    )
    assert result.returncode == 1, (result.returncode, result.stdout, result.stderr)
    report = json.loads(result.stdout)
    targets = {pathlib.Path(target["path"]).name: target for target in report["targets"]}
    assert report["checked"] == report["failed"] == len(expected) and targets.keys() == expected.keys(), report
    for name, (code, diagnostic) in expected.items():
        target = targets[name]
        assert target["status"] == "fail" and any(
            item["severity"] == "error" and item["code"] == code and diagnostic in item["message"]
            for item in target["diagnostics"]
        ), target
    source = pathlib.Path(directory) / "lowering.kova"
    source.write_text("""
@export
@no_suspend
@no_alloc
fn pointer_address(p: *const u8) -> usize { return addr(p) }
@export
@no_suspend
@no_alloc
fn pointer_from_address(a: usize) -> *mut u8 { return unsafe { ptr.from_addr[*mut u8](a) } }
@export
@no_suspend
@no_alloc
fn pointer_retype(p: *mut u8) -> *mut u32 { return unsafe { ptr_cast[*mut u32](p) } }
""")
    for target, width in [(None, 64), ("wasm32-unknown-unknown", 32), ("wasm64-unknown-unknown", 64)]:
        command = [sys.argv[1], "check", str(source), "--emit-llvm", "--opt=0"]
        if target:
            command.append("--target=" + target)
        result = subprocess.run(command, text=True, capture_output=True)
        output = result.stdout + result.stderr
        assert result.returncode == 0, (target, result.returncode, output)
        # usize follows the selected target, including both Wasm pointer widths.
        assert re.search(r"ptrtoint ptr [^\n]+ to i" + str(width) + r"\b", output), (target, output)
        assert re.search(r"inttoptr i" + str(width) + r" [^\n]+ to ptr", output), (target, output)
]=])
add_test(NAME kova_bc04_provenance_rejections COMMAND "${Python3_EXECUTABLE}"
    "${CMAKE_CURRENT_BINARY_DIR}/bc04_provenance_rejections.py" "${_keel_public_exe}")
set_tests_properties(kova_bc04_provenance_rejections PROPERTIES TIMEOUT 120
    ENVIRONMENT "KEEL_FRONTEND_CACHE=0")

option(KEEL_NATIVE_SANITIZER_TESTS "Verify generated error guards and runtime with ASan/UBSan/LSan" OFF)
if(KEEL_NATIVE_SANITIZER_TESTS)
    if(NOT UNIX OR NOT CMAKE_C_COMPILER_ID MATCHES "Clang")
        message(FATAL_ERROR "KEEL_NATIVE_SANITIZER_TESTS requires a Unix Clang toolchain with LeakSanitizer")
    endif()
    find_program(KEEL_SANITIZER_CLANG NAMES clang HINTS "${LLVM_TOOLS_BINARY_DIR}" REQUIRED)

    function(kova_strip_sanitizer_musl_options target)
        if(_keel_musl_triple)
            # Clang's Linux sanitizer runtimes need a dynamically linked glibc executable.
            # The Kova core archive and freestanding leaf objects use the native calling convention.
            get_target_property(compile_options ${target} COMPILE_OPTIONS)
            if(compile_options)
                list(REMOVE_ITEM compile_options ${_keel_musl_compile_options})
                set_property(TARGET ${target} PROPERTY COMPILE_OPTIONS "${compile_options}")
            endif()
            get_target_property(link_options ${target} LINK_OPTIONS)
            if(link_options)
                list(REMOVE_ITEM link_options ${_keel_musl_link_options})
                set_property(TARGET ${target} PROPERTY LINK_OPTIONS "${link_options}")
            endif()
        endif()
    endfunction()

    # This archive replaces kova_rt only in sanitizer tests. Keep the compiler's
    # runtime uninstrumented: its embedded linker does not link sanitizer runtimes.
    add_library(kova_rt_native_sanitizers STATIC)
    foreach(objects IN ITEMS kova_rt_core_objects kova_rt_sys_objects)
        get_target_property(sources ${objects} SOURCES)
        target_sources(kova_rt_native_sanitizers PRIVATE ${sources})
    endforeach()
    if(_keel_rt_arch_object)
        target_sources(kova_rt_native_sanitizers PRIVATE "${_keel_rt_arch_object}")
    endif()
    if(_kova_blake3_asm_objects)
        target_sources(kova_rt_native_sanitizers PRIVATE ${_kova_blake3_asm_objects})
    endif()
    target_include_directories(kova_rt_native_sanitizers PUBLIC runtime/abi/include)
    target_compile_definitions(kova_rt_native_sanitizers PRIVATE KEEL_ASAN_FIBERS=1)
    target_compile_options(kova_rt_native_sanitizers PUBLIC
        -fsanitize=address,undefined -fno-sanitize-recover=all -fno-omit-frame-pointer -fexceptions)
    target_link_options(kova_rt_native_sanitizers INTERFACE -fsanitize=address,undefined)
    target_link_libraries(kova_rt_native_sanitizers PUBLIC Threads::Threads ${CMAKE_DL_LIBS} kova_crypto_rt)
    kova_strip_sanitizer_musl_options(kova_rt_native_sanitizers)
    if(COMMAND kova_attach_native_compress_sanitizer_target)
        kova_attach_native_compress_sanitizer_target(kova_rt_native_sanitizers kova_compress_native_san
            STRIP_MUSL
            SANITIZER_FLAGS -fsanitize=address,undefined -fno-sanitize-recover=all -fno-omit-frame-pointer -fexceptions)
    endif()

    function(kova_link_sanitizer_runtime target)
        if(CMAKE_SYSTEM_NAME STREQUAL "Linux")
            # Either archive can introduce new references to the other on any pass.
            # LINK_GROUP requires CMake 3.24; this project also supports 3.20.
            target_link_libraries(${target} PRIVATE
                "-Wl,--start-group" kova_rt_native_sanitizers kova_rt_core "-Wl,--end-group")
        else()
            target_link_libraries(${target} PRIVATE
                kova_rt_native_sanitizers kova_rt_core kova_rt_native_sanitizers)
        endif()
    endfunction()
    # Reuse the migrated C probe with the instrumented runtime archive.
    set(_keel_runtime_probe_script "${CMAKE_CURRENT_SOURCE_DIR}/tests/migrated_l3/test_runtime.py")
    set(_keel_runtime_probe_source "${CMAKE_CURRENT_BINARY_DIR}/runtime_native_sanitizers.c")
    set(_keel_runtime_probe_generator "${CMAKE_CURRENT_BINARY_DIR}/generate_runtime_sanitizer_probe.py")
    file(GENERATE OUTPUT "${_keel_runtime_probe_generator}" CONTENT [=[
from pathlib import Path
import runpy
import sys

probe = runpy.run_path(sys.argv[1])["C_PROBE"]
Path(sys.argv[2]).write_text(
    probe + "\nint main(void) { return (int)keel_test_runtime_cases(); }\n", encoding="utf-8")
]=])
    add_custom_command(
        OUTPUT "${_keel_runtime_probe_source}"
        COMMAND "${Python3_EXECUTABLE}" "${_keel_runtime_probe_generator}"
                "${_keel_runtime_probe_script}" "${_keel_runtime_probe_source}"
        DEPENDS "${_keel_runtime_probe_generator}" "${_keel_runtime_probe_script}"
        VERBATIM)
    add_executable(kova_runtime_native_sanitizers "${_keel_runtime_probe_source}")
    kova_strip_sanitizer_musl_options(kova_runtime_native_sanitizers)
    kova_link_sanitizer_runtime(kova_runtime_native_sanitizers)
    add_test(NAME kova_runtime_native_sanitizers COMMAND kova_runtime_native_sanitizers)
    set_tests_properties(kova_runtime_native_sanitizers PROPERTIES ENVIRONMENT
        "ASAN_OPTIONS=detect_leaks=1:halt_on_error=1;UBSAN_OPTIONS=halt_on_error=1:print_stacktrace=1;LSAN_OPTIONS=exitcode=23")
    add_test(NAME kova_issue071_err_guard_fault_native_sanitizers
        COMMAND "${Python3_EXECUTABLE}" "${CMAKE_CURRENT_SOURCE_DIR}/tests/test_err_guard_native_sanitizers.py"
            "${_keel_public_exe}" "${KEEL_SANITIZER_CLANG}" "$<TARGET_FILE:kova_rt_native_sanitizers>"
            "$<TARGET_FILE:kova_rt_core>"
        WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}")
endif()

add_test(NAME kova_native_extensions
    COMMAND "${Python3_EXECUTABLE}" "${CMAKE_CURRENT_SOURCE_DIR}/scripts/relocated_sdk.py" extensions
        "${_keel_public_exe}" native)
set_tests_properties(kova_native_extensions PROPERTIES TIMEOUT 600)
if(CMAKE_SYSTEM_NAME STREQUAL "Linux" AND CMAKE_SYSTEM_PROCESSOR STREQUAL "x86_64"
   AND CMAKE_BUILD_TYPE STREQUAL "Release")
    # Reserve all four release CI slots for the cold build to avoid oversubscription.
    set_tests_properties(kova_native_extensions PROPERTIES PROCESSORS 4)
endif()
if(KEEL_HAS_RUNTIME_wasm32)
    add_test(NAME kova_native_extensions_wasm
        COMMAND "${Python3_EXECUTABLE}" "${CMAKE_CURRENT_SOURCE_DIR}/scripts/relocated_sdk.py" extensions
            "${_keel_public_exe}" wasm)
    set_tests_properties(kova_native_extensions_wasm PROPERTIES TIMEOUT 300)
endif()

find_program(KEEL_NODE_EXECUTABLE NAMES node nodejs)
if(KEEL_NODE_EXECUTABLE)
    execute_process(COMMAND "${KEEL_NODE_EXECUTABLE}" -e
        "require('node:test'); if (typeof Response !== 'function') process.exit(1)"
        RESULT_VARIABLE _keel_node_test_support ERROR_QUIET)
    if(_keel_node_test_support STREQUAL "0")
        add_test(NAME kova_wasm_loader_node_tests COMMAND "${KEEL_NODE_EXECUTABLE}"
            "${CMAKE_CURRENT_SOURCE_DIR}/tests/wasm/test_wasm_loader.mjs")
        if(KEEL_HAS_RUNTIME_wasm32)
            add_test(NAME kova_wasm_trace_recorder_tests COMMAND "${KEEL_NODE_EXECUTABLE}"
                "${CMAKE_CURRENT_SOURCE_DIR}/tests/wasm/test_wasm_trace_recorder.mjs")
            set_tests_properties(kova_wasm_trace_recorder_tests PROPERTIES
                ENVIRONMENT "CLANG=${KEEL_WASM_CLANG}")
        endif()
        set(_kova_match_targets "")
        foreach(_arch IN ITEMS wasm32 wasm64)
            if(KEEL_HAS_RUNTIME_${_arch})
                list(APPEND _kova_match_targets "${_arch}")
            endif()
        endforeach()
        list(JOIN _kova_match_targets " " _kova_match_archs)
        set_property(TEST kova_kov2083_match_parity APPEND PROPERTY ENVIRONMENT
            "KOVA_MATCH_NODE=${KEEL_NODE_EXECUTABLE}" "KOVA_MATCH_WASM=${_kova_match_archs}")
        function(kova_add_wasm_node_test name mode)
            add_test(NAME "${name}" COMMAND "${KEEL_NODE_EXECUTABLE}"
                "${CMAKE_CURRENT_SOURCE_DIR}/tests/wasm/test_wasm_cli.mjs"
                "${mode}" "${_keel_public_exe}")
        endfunction()
        if(KEEL_HAS_RUNTIME_wasm32)
            kova_add_wasm_node_test(kova_wasm32_node_tests wasm32-unknown-unknown)
            add_test(NAME kova_direct_backend_tests COMMAND "${Python3_EXECUTABLE}"
                "${CMAKE_CURRENT_SOURCE_DIR}/tests/tooling/test_direct_backend.py"
                "${_keel_public_exe}" "${KEEL_NODE_EXECUTABLE}")
            if(KEEL_SPLIT_SLOW_CTESTS)
                foreach(shard RANGE 1 3)
                    kova_add_wasm_node_test(kova_wasm_layered_node_tests_${shard} layered-${shard})
                    set_tests_properties(kova_wasm_layered_node_tests_${shard}
                        PROPERTIES COST 24 PROCESSORS 1)
                endforeach()
            else()
                kova_add_wasm_node_test(kova_wasm_layered_node_tests layered)
            endif()
            add_test(NAME kova_wasm_ai_split_e2e_tests COMMAND "${KEEL_NODE_EXECUTABLE}"
                "${CMAKE_CURRENT_SOURCE_DIR}/tests/wasm/test_wasm_ai_split_e2e.mjs" "${_keel_public_exe}")
            if(KEEL_HAS_RUNTIME_wasip2)
                kova_add_wasm_node_test(kova_wasip2_node_tests wasm32-wasip2)
                kova_add_wasm_node_test(kova_wasip2_structured_log_tests wasip2-structured-logs)
                add_test(NAME kova_wasm_stdlib_tier2 COMMAND "${KEEL_NODE_EXECUTABLE}"
                    "${CMAKE_CURRENT_SOURCE_DIR}/tests/wasm/test_wasm_stdlib_tier2.mjs"
                    "${CMAKE_CURRENT_BINARY_DIR}")
                set_tests_properties(kova_wasm_stdlib_tier2 PROPERTIES
                    ENVIRONMENT "KOVA=${_keel_public_exe}")
            endif()
        endif()
        if(KEEL_HAS_RUNTIME_wasm64)
            kova_add_wasm_node_test(kova_wasm64_node_tests wasm64-unknown-unknown)
        endif()
    endif()
endif()

function(kova_add_migrated_l3_test suite)
    add_test(NAME kova_${suite}_tests
        COMMAND "${Python3_EXECUTABLE}" "${CMAKE_CURRENT_SOURCE_DIR}/tests/migrated_l3/test_${suite}.py"
                ${ARGN})
endfunction()

function(kova_add_migrated_l3_shard suite shard count cost)
    add_test(NAME kova_${suite}_tests_${shard}
        COMMAND "${Python3_EXECUTABLE}"
                "${CMAKE_CURRENT_SOURCE_DIR}/tests/migrated_l3/run_unittest_shard.py"
                --suite "${suite}" --compiler "${_keel_public_exe}"
                --shard "${shard}/${count}")
    set_tests_properties(kova_${suite}_tests_${shard} PROPERTIES
        COST ${cost}
        PROCESSORS 1
        ENVIRONMENT "KEEL_TEST_TMP_PARENT=${CMAKE_CURRENT_BINARY_DIR}/it")
endfunction()

function(kova_check_l3_llvm_tool result executable)
    execute_process(COMMAND "${executable}" --version
        RESULT_VARIABLE status OUTPUT_VARIABLE version ERROR_QUIET TIMEOUT 10)
    string(REGEX MATCH "LLVM version ([0-9]+\\.[0-9]+\\.[0-9]+)" reported "${version}")
    set(expected "${LLVM_VERSION_MAJOR}.${LLVM_VERSION_MINOR}.${LLVM_VERSION_PATCH}")
    if(KEEL_SHARED_LLVM_BRIDGE)
        # The SDK's command-line tools are distributed separately on macOS.
        set(version_matches FALSE)
        if(CMAKE_MATCH_1 MATCHES "^23\\.")
            set(version_matches TRUE)
        endif()
    elseif(CMAKE_MATCH_1 STREQUAL expected)
        set(version_matches TRUE)
    endif()
    if(status STREQUAL "0" AND version_matches)
        set(${result} TRUE PARENT_SCOPE)
    else()
        set(${result} FALSE PARENT_SCOPE)
    endif()
endfunction()

function(kova_find_l3_llvm_tool variable tool)
    set(${variable} "" CACHE FILEPATH "Path to ${tool} from the selected LLVM SDK")
    if(${variable})
        kova_check_l3_llvm_tool(matches "${${variable}}")
        if(NOT matches)
            message(FATAL_ERROR "${variable} (${${variable}}) is not a compatible LLVM ${tool}.")
        endif()
        return()
    endif()

    set(directories "${LLVM_TOOLS_BINARY_DIR}")
    set(major "${LLVM_VERSION_MAJOR}")
    if(KEEL_SHARED_LLVM_BRIDGE)
        set(major 23)
        list(APPEND directories "$ENV{LLVM_ROOT}/bin")
    endif()
    if(WIN32)
        list(APPEND directories "$ENV{ProgramFiles}/LLVM/bin")
    endif()
    cmake_path(CONVERT "$ENV{PATH}" TO_CMAKE_PATH_LIST path)
    list(APPEND directories ${path})
    list(REMOVE_DUPLICATES directories)
    foreach(directory IN LISTS directories)
        foreach(name IN ITEMS "${tool}" "${tool}-${major}")
            set(candidate "${directory}/${name}${CMAKE_EXECUTABLE_SUFFIX}")
            if(EXISTS "${candidate}")
                kova_check_l3_llvm_tool(matches "${candidate}")
                if(matches)
                    set(${variable} "${candidate}" PARENT_SCOPE)
                    return()
                endif()
            endif()
        endforeach()
    endforeach()
endfunction()

kova_find_l3_llvm_tool(KEEL_L3_LLVM_OPT opt)
kova_find_l3_llvm_tool(KEEL_L3_LLVM_AS llvm-as)
if((NOT KEEL_L3_LLVM_OPT OR NOT KEEL_L3_LLVM_AS) AND NOT KEEL_SHARED_LLVM_BRIDGE)
    # The Windows CI fallback SDK installs LLVM libraries with LLVM_BUILD_TOOLS=OFF.
    # Use that same SDK's IR reader, verifier and pass pipeline for the test invocations.
    set(_kova_l3_llvm_probe "${CMAKE_CURRENT_BINARY_DIR}/l3_llvm_probe.cpp")
    file(GENERATE OUTPUT "${_kova_l3_llvm_probe}" CONTENT [=[
#include <llvm/IR/Module.h>
#include <llvm/IR/Verifier.h>
#include <llvm/IRReader/IRReader.h>
#include <llvm/Passes/PassBuilder.h>
#include <llvm/Support/SourceMgr.h>
#include <llvm/Support/raw_ostream.h>

#include <string_view>

int main(int argc, char** argv) {
    const auto arg = [argv](int i) { return std::string_view(argv[i]); };
    const char* input;
    const bool optimize = argc == 6 && arg(1) == "-passes=default<O2>,verify" &&
                          arg(2) == "-S" && arg(4) == "-o" && arg(5) == "-";
    if (argc == 3 && arg(1) == "--disable-output") {
        input = argv[2];
    } else if (argc == 4 && arg(1) == "-passes=verify" && arg(2) == "-disable-output") {
        input = argv[3];
    } else if (optimize) {
        input = argv[3];
    } else {
        llvm::errs() << "Unsupported LLVM IR test arguments\n";
        return 2;
    }

    llvm::LLVMContext context;
    llvm::SMDiagnostic diagnostic;
    auto module = llvm::parseIRFile(input, diagnostic, context);
    if (!module) {
        diagnostic.print(argv[0], llvm::errs());
        return 1;
    }
    if (llvm::verifyModule(*module, &llvm::errs())) return 1;
    if (optimize) {
        llvm::LoopAnalysisManager loops;
        llvm::FunctionAnalysisManager functions;
        llvm::CGSCCAnalysisManager sccs;
        llvm::ModuleAnalysisManager modules;
        llvm::PassBuilder builder;
        builder.registerLoopAnalyses(loops);
        builder.registerFunctionAnalyses(functions);
        builder.registerCGSCCAnalyses(sccs);
        builder.registerModuleAnalyses(modules);
        builder.crossRegisterProxies(loops, functions, sccs, modules);
        auto pipeline = builder.buildPerModuleDefaultPipeline(llvm::OptimizationLevel::O2);
        pipeline.run(*module, modules);
        if (llvm::verifyModule(*module, &llvm::errs())) return 1;
        module->print(llvm::outs(), nullptr);
    }
    return 0;
}
]=])
    add_executable(kova_l3_llvm_probe "${_kova_l3_llvm_probe}")
    target_include_directories(kova_l3_llvm_probe SYSTEM PRIVATE ${LLVM_INCLUDE_DIRS})
    if(_keel_lld_is_shared)
        target_link_libraries(kova_l3_llvm_probe PRIVATE ${_keel_llvm_link_libs})
    else()
        llvm_map_components_to_libnames(_keel_l3_llvm_libs irreader passes)
        target_link_libraries(kova_l3_llvm_probe PRIVATE ${_keel_l3_llvm_libs})
    endif()
    keel_apply_host_link_options(kova_l3_llvm_probe)
    foreach(tool IN ITEMS KEEL_L3_LLVM_OPT KEEL_L3_LLVM_AS)
        if(NOT ${tool})
            set(${tool} "$<TARGET_FILE:kova_l3_llvm_probe>")
        endif()
    endforeach()
endif()
if(KEEL_L3_LLVM_AS)
    kova_add_migrated_l3_test(cgu_codegen "${_keel_public_exe}" "${_keel_backend_rsp}"
        --llvm-as "${KEEL_L3_LLVM_AS}" --probe-harness "${_keel_stage1_test_exe}")
else()
    message(STATUS "LLVM 23 llvm-as unavailable. Install it to enable the cgu_codegen suite.")
endif()
kova_add_migrated_l3_test(debug_decode "${_keel_public_exe}" --backend-rsp "${_keel_backend_rsp}")
if(KEEL_L3_LLVM_OPT)
    kova_add_migrated_l3_test(dwarf_debug "${_keel_public_exe}" --llvm-opt "${KEEL_L3_LLVM_OPT}")
    kova_add_migrated_l3_test(llvm_ir_contracts "${_keel_public_exe}" --llvm-opt "${KEEL_L3_LLVM_OPT}")
else()
    kova_add_migrated_l3_test(dwarf_debug "${_keel_public_exe}")
    message(STATUS "LLVM 23 opt unavailable. Install it to enable the llvm_ir_contracts suite.")
endif()

set(_keel_parallel_migrated_l3_suites
    build_system doc_tool ephemeral_probe governance_cli lint_check llvm_perf
    positional_call_labels
    obs_agent_stream obs_manifest_gov runtime wasm_size_timings wasm_split)
if(KEEL_SPLIT_SLOW_CTESTS)
    list(REMOVE_ITEM _keel_parallel_migrated_l3_suites build_system lint_check)
endif()
foreach(suite IN LISTS _keel_parallel_migrated_l3_suites)
    kova_add_migrated_l3_test(${suite} "${_keel_public_exe}")
endforeach()
foreach(suite IN ITEMS obs_agent_stream obs_manifest_gov)
    add_custom_target(kova_${suite}_tests DEPENDS kova)
endforeach()
if(KEEL_SPLIT_SLOW_CTESTS)
    foreach(shard RANGE 1 4)
        kova_add_migrated_l3_shard(lint_check ${shard} 4 58)
    endforeach()
    foreach(shard RANGE 1 3)
        kova_add_migrated_l3_shard(build_system ${shard} 3 32)
    endforeach()
endif()

foreach(suite IN ITEMS frontend global_cache pipeline)
    kova_add_migrated_l3_test(${suite})
    set_tests_properties(kova_${suite}_tests PROPERTIES ENVIRONMENT "KOVA=${_keel_public_exe}")
endforeach()

kova_add_migrated_l3_test(ed25519)
set_tests_properties(kova_ed25519_tests PROPERTIES
    ENVIRONMENT "KOVA=${_keel_public_exe};KEEL_BACKEND_RSP=${_keel_backend_rsp}")

if(WIN32 AND KEEL_OBSD_EXECUTABLE)
    add_test(NAME kova_obsd_help COMMAND "${KEEL_OBSD_EXECUTABLE}" --help)
endif()
if(UNIX AND KEEL_OBSD_EXECUTABLE)
    add_custom_target(kova_obs_client_cursor_tests DEPENDS kova kova-obsd)
    add_test(NAME kova_obs_client_cursor_tests
        COMMAND "${Python3_EXECUTABLE}" -B "${CMAKE_CURRENT_SOURCE_DIR}/tests/migrated_l3/test_obs_client_cursor.py"
                --kova "${_keel_public_exe}" --obsd "${KEEL_OBSD_EXECUTABLE}")
    include("${CMAKE_CURRENT_SOURCE_DIR}/tests/obsd_windows/register.cmake")
    set(_keel_obsd_test_daemon "${KEEL_OBSD_EXECUTABLE}")
    if(APPLE)
        # Darwin checks RLIMIT_FSIZE against the descriptor offset before applying O_APPEND.
        # For the audit short-write fixture, place the offset at EOF so the kernel
        # returns a genuine short write even after the daemon repairs the log tail.
        set(_keel_obsd_test_source "${CMAKE_CURRENT_BINARY_DIR}/obsd_test_append_limit.c")
        file(GENERATE OUTPUT "${_keel_obsd_test_source}" CONTENT [=[
#include <fcntl.h>
#include <sys/resource.h>
#include <sys/stat.h>
#include <unistd.h>

static ssize_t write_with_append_limit(int fd, const void *buffer, size_t size) {
    struct rlimit limit;
    if (getrlimit(RLIMIT_FSIZE, &limit) == 0 && limit.rlim_cur != RLIM_INFINITY) {
        const int flags = fcntl(fd, F_GETFL);
        struct stat info;
        if (flags >= 0 && (flags & O_APPEND) && fstat(fd, &info) == 0 && S_ISREG(info.st_mode)) {
            if (lseek(fd, 0, SEEK_END) < 0) return -1;
        }
    }
    return write(fd, buffer, size);
}

typedef ssize_t (*write_fn)(int, const void *, size_t);
__attribute__((used, section("__DATA,__interpose")))
static const struct { write_fn replacement; write_fn original; }
    append_limit_interposer = {write_with_append_limit, write};
]=])
        add_library(kova_obsd_test_append_limit SHARED "${_keel_obsd_test_source}")
        keel_enable_warnings(kova_obsd_test_append_limit)
        set(_keel_obsd_test_daemon "${CMAKE_CURRENT_BINARY_DIR}/obsd-mtls/run-obsd")
        file(GENERATE OUTPUT "${_keel_obsd_test_daemon}" CONTENT [=[#!/bin/sh
export DYLD_INSERT_LIBRARIES="$KEEL_OBSD_TEST_APPEND_LIMIT"
exec "$KEEL_OBSD_TEST_BINARY" "$@"
]=] FILE_PERMISSIONS OWNER_READ OWNER_WRITE OWNER_EXECUTE)
    endif()
    kova_add_migrated_l3_test(obsd_mtls "${_keel_obsd_test_daemon}"
        --kova "${_keel_public_exe}" --stub-library "$<TARGET_FILE:kova_rt_obs_stub>")
    add_custom_target(kova_obsd_mtls_tests DEPENDS kova kova-obsd kova_rt_obs_stub)
    if(TARGET kova_obsd_test_append_limit)
        add_dependencies(kova_obsd_mtls_tests kova_obsd_test_append_limit)
    endif()
    # The mTLS fixture compiles a C client against the two observation archives.
    # Append the host runtime after those archives for native runtime services.
    set(_keel_obsd_test_cc "${CMAKE_CURRENT_BINARY_DIR}/obsd-mtls/cc-with-runtime")
    file(GENERATE OUTPUT "${_keel_obsd_test_cc}" CONTENT [=[#!/bin/sh
exec "$KEEL_OBSD_TEST_CC" "$@" "$KEEL_OBSD_TEST_RT"
]=] FILE_PERMISSIONS OWNER_READ OWNER_WRITE OWNER_EXECUTE)
    set_property(TEST kova_obsd_mtls_tests APPEND PROPERTY ENVIRONMENT
        "CC=\"${_keel_obsd_test_cc}\"" "KEEL_OBSD_TEST_CC=${CMAKE_C_COMPILER}"
        "KEEL_OBSD_TEST_RT=$<TARGET_FILE:kova_rt>")
    if(APPLE)
        set_property(TEST kova_obsd_mtls_tests APPEND PROPERTY ENVIRONMENT
            "KEEL_OBSD_TEST_APPEND_LIMIT=$<TARGET_FILE:kova_obsd_test_append_limit>"
            "KEEL_OBSD_TEST_BINARY=${KEEL_OBSD_EXECUTABLE}")
    endif()
endif()

kova_add_migrated_l3_test(tool_dispatch "${_keel_public_exe}")
set_tests_properties(kova_tool_dispatch_tests PROPERTIES TIMEOUT 120)
kova_add_migrated_l3_test(tooling_ffi "${_keel_public_exe}")

add_test(NAME kova_native_runtime_search
    COMMAND "${Python3_EXECUTABLE}" "${CMAKE_CURRENT_SOURCE_DIR}/tests/migrated_l3/test_native_runtime_search.py"
            "${_keel_public_exe}")

if(APPLE OR CMAKE_SYSTEM_NAME STREQUAL "Linux")
    add_test(NAME kova_relocated_crypto_tests
        COMMAND "${Python3_EXECUTABLE}" "${CMAKE_CURRENT_SOURCE_DIR}/scripts/relocated_sdk.py" crypto
        "${_keel_public_exe}"
        "${_keel_std_crypto_ed25519}"
        "$<TARGET_FILE:kova_rt>" "$<TARGET_FILE:kova_crypto_rt>" "$<TARGET_FILE:kova_rt_compact>"
        "$<TARGET_FILE:kova_rt_core>")
    add_test(NAME kova_build_system_native COMMAND "${Python3_EXECUTABLE}"
        "${CMAKE_CURRENT_SOURCE_DIR}/tests/test_native_build.py"
        "${_keel_public_exe}" "${_keel_stage1_test_exe}")
endif()

add_test(NAME kova_cross_worktree_singleflight COMMAND "${CMAKE_COMMAND}" -E env
    "KOVA_BIN=${_keel_public_exe}" "${Python3_EXECUTABLE}"
    "${CMAKE_CURRENT_SOURCE_DIR}/tests/cli/test_cross_worktree_singleflight.py")

function(kova_link_test_runtime target)
    kova_link_test_runtime_archive(${target} kova_rt ${ARGN})
endfunction()

function(kova_link_test_runtime_archive target native)
    if(CMAKE_SYSTEM_NAME STREQUAL "Linux")
        # Adapters can both supply and consume runtime symbols. CMake 3.20
        # predates LINK_GROUP, so use the linker flags directly.
        target_link_libraries(${target} PRIVATE
            "-Wl,--start-group" ${ARGN} ${native} kova_rt_core "-Wl,--end-group")
    else()
        target_link_libraries(${target} PRIVATE ${ARGN} ${native} kova_rt_core ${ARGN} ${native})
    endif()
endfunction()

function(kova_rt053_test slice name source)
    set(target rt053_${name})
    if(name STREQUAL "abi")
        set(target test_rt053_abi)
    endif()
    add_executable(${target} "${source}")
    target_compile_features(${target} PRIVATE c_std_11)
    target_include_directories(${target} PRIVATE runtime/native runtime/obs runtime/abi/include)
    if("METERED" IN_LIST ARGN)
        # This object must resolve stackless symbols before archive extraction.
        target_link_libraries(${target} PRIVATE kova_rt_metered)
        target_compile_definitions(${target} PRIVATE METERED=1)
    endif()
    if("ATTACHED" IN_LIST ARGN)
        target_compile_definitions(${target} PRIVATE RT053_METER_ATTACHED=1)
    endif()
    if(TARGET rt053_fixture)
        target_link_libraries(${target} PRIVATE rt053_fixture)
    endif()
    if(COMMAND kova_add_sanitizer_runtime)
        kova_link_test_runtime_archive(${target} kova_rt_sanitizer)
        set_property(GLOBAL APPEND PROPERTY KOVA_RT053_SANITIZER_TESTS rt053_${name})
        set_property(GLOBAL APPEND PROPERTY KOVA_RT053_REQUIRED_PROVIDERS ${_rt053_${slice}})
    else()
        kova_link_test_runtime(${target})
    endif()
    if(TARGET Threads::Threads)
        target_link_libraries(${target} PRIVATE Threads::Threads)
    endif()
    add_dependencies(rt053_${slice} ${target})
    add_test(NAME rt053_${name} COMMAND ${target})
    set_tests_properties(rt053_${name} PROPERTIES LABELS "rt053;rt053-${slice};unit" TIMEOUT 120)
endfunction()

function(kova_register_rt053_tests)
    add_custom_target(rt053_all)
    add_executable(rt053_bench EXCLUDE_FROM_ALL
        benchmarks/runtime/rt053_driver.c
        benchmarks/runtime/rt053_open_loop.c
        benchmarks/runtime/rt053_workloads.c)
    target_compile_features(rt053_bench PRIVATE c_std_11)
    target_include_directories(rt053_bench PRIVATE runtime/native runtime/obs runtime/abi/include)
    kova_link_test_runtime(rt053_bench)
    if(TARGET Threads::Threads)
        target_link_libraries(rt053_bench PRIVATE Threads::Threads)
    endif()
    add_custom_target(rt053_existing)
    add_dependencies(rt053_all rt053_existing)
    foreach(n RANGE 0 8)
        add_custom_target(rt053_s${n})
        add_dependencies(rt053_all rt053_s${n})
    endforeach()

    # Every sealed slice must be represented in the acceptance matrix.
    set(dir "${CMAKE_CURRENT_SOURCE_DIR}/tests/rt_c99")
    file(GLOB sources CONFIGURE_DEPENDS "${dir}/test_rt053_*.c" "${dir}/rt053_fixture.c")
    if("${dir}/rt053_fixture.c" IN_LIST sources)
        add_library(rt053_fixture OBJECT "${dir}/rt053_fixture.c")
        target_compile_features(rt053_fixture PUBLIC c_std_11)
        target_include_directories(rt053_fixture PUBLIC runtime/native runtime/obs runtime/abi/include)
        if(KOVA_RT053_TEST_HOOKS)
            target_compile_definitions(rt053_fixture PUBLIC KOVA_RT_TEST_HOOKS=1)
        endif()
        if(COMMAND kova_add_sanitizer_runtime)
            target_compile_options(rt053_fixture PRIVATE "-fsanitize=${KEEL_RUNTIME_SANITIZER}"
                -fno-omit-frame-pointer -fno-sanitize-recover=all)
        endif()
    endif()
    if("${dir}/test_rt053_abi.c" IN_LIST sources)
        kova_rt053_test(s0 abi "${dir}/test_rt053_abi.c")
        kova_rt053_test(s0 abi_metered "${dir}/test_rt053_abi.c" METERED ATTACHED)
        # Keep the C99 test_* entry point and the slice runner's executable name.
        add_custom_command(TARGET test_rt053_abi POST_BUILD
            COMMAND "${CMAKE_COMMAND}" -E copy_if_different "$<TARGET_FILE:test_rt053_abi>"
                "$<TARGET_FILE_DIR:test_rt053_abi>/rt053_abi${CMAKE_EXECUTABLE_SUFFIX}"
            VERBATIM)
    endif()
    if("${dir}/test_rt053_park.c" IN_LIST sources)
        kova_rt053_test(s1 park_default "${dir}/test_rt053_park.c")
        kova_rt053_test(s1 park_metered_empty "${dir}/test_rt053_park.c" METERED)
        kova_rt053_test(s1 park_metered_attached "${dir}/test_rt053_park.c" METERED ATTACHED)
    endif()
    set(s1 channel hot_io)
    set(s2 trampoline budget)
    set(s3 resource pressure reclaim)
    set(s4 credit native_admission)
    set(s5 fair ingress inbox)
    set(s6 completion reactor offload cancel)
    set(s7 precise tpc tpc_hol)
    set(s8 latency integration shutdown)
    foreach(n RANGE 1 8)
        foreach(name IN LISTS s${n})
            kova_rt053_test(s${n} ${name} "${dir}/test_rt053_${name}.c")
        endforeach()
    endforeach()

    set(existing vt_timer_batch)
    if(NOT WIN32)
        # test_audit_052_sched_core.c uses C11 aligned_alloc(), unsupported by the MSVC CRT.
        list(APPEND existing audit_052_sched_core vt_park_linearization vt_channel_single)
    endif()
    foreach(name IN LISTS existing)
        kova_rt053_test(existing existing_${name} "${dir}/test_${name}.c")
    endforeach()
endfunction()

add_executable(kova_obs_header_tests tests/obs053/s1/test_header.c)
target_include_directories(kova_obs_header_tests PRIVATE runtime/abi/include)
set_target_properties(kova_obs_header_tests PROPERTIES C_STANDARD 99 C_EXTENSIONS OFF)
if(MSVC)
    target_compile_options(kova_obs_header_tests PRIVATE /std:c11 /Za)
else()
    target_compile_options(kova_obs_header_tests PRIVATE -std=c99 -pedantic-errors)
endif()
add_test(NAME kova_obs_header_tests COMMAND kova_obs_header_tests)

add_executable(kova_obs_safepoint_tests tests/rt_c99/test_kova_obs_safepoint.c)
target_compile_features(kova_obs_safepoint_tests PRIVATE c_std_11)
kova_link_test_runtime(kova_obs_safepoint_tests)
if(NOT WIN32)
    target_link_libraries(kova_obs_safepoint_tests PRIVATE Threads::Threads)
endif()
if(APPLE)
    target_link_options(kova_obs_safepoint_tests PRIVATE "LINKER:-dead_strip")
endif()
keel_enable_warnings(kova_obs_safepoint_tests)
add_test(NAME kova_obs_safepoint_tests COMMAND kova_obs_safepoint_tests)

foreach(case IN ITEMS ring pool rotation persistence clock)
    if(case STREQUAL "ring")
        set(obs_source tests/rt_c99/test_kova_obs_ring.c)
    else()
        set(obs_source tests/obs053/s1/test_${case}.c)
    endif()
    add_executable(kova_obs_${case}_tests ${obs_source})
    target_compile_features(kova_obs_${case}_tests PRIVATE c_std_11)
    kova_link_test_runtime(kova_obs_${case}_tests)
    if(NOT WIN32)
        target_link_libraries(kova_obs_${case}_tests PRIVATE Threads::Threads)
    endif()
    if(APPLE)
        target_link_options(kova_obs_${case}_tests PRIVATE "LINKER:-dead_strip")
    endif()
    keel_enable_warnings(kova_obs_${case}_tests)
    add_test(NAME kova_obs_${case}_tests COMMAND kova_obs_${case}_tests)
endforeach()

if(UNIX AND NOT KEEL_PREBUILT_RUNTIME_DIR)
    add_executable(kova_hotpatch_v2 tests/rt_c99/test_rt_hotpatch_v2.c)
    target_include_directories(kova_hotpatch_v2 PRIVATE runtime/abi/include)
    kova_link_test_runtime(kova_hotpatch_v2 Threads::Threads ${CMAKE_DL_LIBS})
    add_test(NAME kova_hotpatch_v2 COMMAND kova_hotpatch_v2)
    set_tests_properties(kova_hotpatch_v2 PROPERTIES TIMEOUT 60)
endif()

if(NOT KEEL_PREBUILT_RUNTIME_DIR)
    add_executable(kova_rt_wasm_json_tests tests/test_rt_wasm_json.c)
    if(KOVA_RT_PURE_TYPES)
        kova_link_test_runtime(kova_rt_wasm_json_tests)
    else()
        target_sources(kova_rt_wasm_json_tests PRIVATE runtime/native/rt_wasm_json.c)
    endif()
    target_include_directories(kova_rt_wasm_json_tests PRIVATE runtime/abi/include)
    keel_enable_warnings(kova_rt_wasm_json_tests)
    add_test(NAME kova_rt_wasm_json_tests COMMAND kova_rt_wasm_json_tests)
endif()

# MSVC enables the runtime headers' C11 atomics in its C11 mode.
set(_keel_runtime_test_c_standard 99)
if(MSVC)
    set(_keel_runtime_test_c_standard 11)
endif()

function(kova_add_runtime_test module)
    set(target kova_rt_${module}_tests)
    add_executable(${target} tests/rt_c99/test_rt_${module}.c)
    set_target_properties(${target} PROPERTIES C_STANDARD ${_keel_runtime_test_c_standard} C_EXTENSIONS OFF)
    kova_link_test_runtime(${target} ${ARGN})
    keel_enable_warnings(${target})
    add_test(NAME ${target} COMMAND ${target})
endfunction()

# Each VT track owns its probes. Use the source stem as the build and CTest name.
set(_kova_vt_probe_targets)
set(_kova_vt_probes tests/rt_c99/test_vtn_abi.c)
foreach(feature IN ITEMS mail idle tpc edf policy sysmon shard)
    file(GLOB probes CONFIGURE_DEPENDS "tests/rt_c99/test_vtn_${feature}_*.c")
    list(APPEND _kova_vt_probes ${probes})
endforeach()
foreach(probe IN LISTS _kova_vt_probes)
    get_filename_component(target "${probe}" NAME_WE)
    list(APPEND _kova_vt_probe_targets "${target}")
    add_executable(${target} "${probe}")
    set_target_properties(${target} PROPERTIES C_STANDARD 11 C_EXTENSIONS OFF)
    target_include_directories(${target} PRIVATE runtime/native)
    kova_link_test_runtime(${target})
    keel_enable_warnings(${target})
    add_test(NAME ${target} COMMAND ${target})
    set_tests_properties(${target} PROPERTIES TIMEOUT 90)
endforeach()

kova_add_runtime_test(carrier_sched)
if(NOT MSVC)
    target_compile_options(kova_rt_carrier_sched_tests PRIVATE -fexceptions)
endif()
if(CMAKE_SYSTEM_NAME STREQUAL "Linux")
    target_link_libraries(kova_rt_carrier_sched_tests PRIVATE m)
endif()
set_tests_properties(kova_rt_carrier_sched_tests PROPERTIES TIMEOUT 90)
kova_add_runtime_test(sched_pressure)
set_target_properties(kova_rt_sched_pressure_tests PROPERTIES C_STANDARD 11)
set_tests_properties(kova_rt_sched_pressure_tests PROPERTIES TIMEOUT 60)
kova_add_runtime_test(sched_deque)
set_target_properties(kova_rt_sched_deque_tests PROPERTIES C_STANDARD 11)
set_tests_properties(kova_rt_sched_deque_tests PROPERTIES TIMEOUT 60)
kova_add_runtime_test(sched_park)
set_target_properties(kova_rt_sched_park_tests PROPERTIES C_STANDARD 11)
set_tests_properties(kova_rt_sched_park_tests PROPERTIES TIMEOUT 60)
kova_add_runtime_test(sched_timer)
set_target_properties(kova_rt_sched_timer_tests PROPERTIES C_STANDARD 11)
set_tests_properties(kova_rt_sched_timer_tests PROPERTIES TIMEOUT 60)
kova_add_runtime_test(timer_heap)
set_target_properties(kova_rt_timer_heap_tests PROPERTIES C_STANDARD 11)
set_tests_properties(kova_rt_timer_heap_tests PROPERTIES TIMEOUT 60)
kova_add_runtime_test(pal_io_fswatch)
set_target_properties(kova_rt_pal_io_fswatch_tests PROPERTIES C_STANDARD 11)
if(CMAKE_SYSTEM_NAME STREQUAL "Linux")
    target_link_options(kova_rt_pal_io_fswatch_tests PRIVATE -Wl,--wrap=inotify_add_watch)
endif()
set_tests_properties(kova_rt_pal_io_fswatch_tests PROPERTIES TIMEOUT 60)
kova_add_runtime_test(wait_core kova_rt_obs_stub)
set_target_properties(kova_rt_wait_core_tests PROPERTIES C_STANDARD 11)
set_tests_properties(kova_rt_wait_core_tests PROPERTIES TIMEOUT 60)
kova_add_runtime_test(sync)
add_test(NAME kova_rt_select_cancel COMMAND kova_rt_sync_tests)
set_tests_properties(kova_rt_select_cancel PROPERTIES ENVIRONMENT "KOVA_SYNC_TEST=select_cancel" TIMEOUT 60)
add_test(NAME kova_rt_select_budget COMMAND kova_rt_sync_tests)
set_tests_properties(kova_rt_select_budget PROPERTIES
    ENVIRONMENT "KOVA_SYNC_TEST=select_budget"
    PASS_REGULAR_EXPRESSION "async frame budget exceeded" TIMEOUT 60)
# Run the native exception check alongside the standalone C99 sync suite.
file(CONFIGURE OUTPUT "${CMAKE_CURRENT_BINARY_DIR}/rt_sync_native_unwind.cpp" CONTENT [=[
#include "kova/runtime/rt_conc.h"
#include "kova/runtime/rt_core.h"

#include <cstdio>
#include <cstdlib>

extern "C" int keel_test_rt_sync_c99_main(void);

namespace {
void check(bool condition, const char* message) {
    if (!condition) {
        std::fputs(message, stderr);
        std::fputc('\n', stderr);
        std::abort();
    }
}

void test_task_scope_guard_native_unwind() {
    struct Trap {};
    struct Guard {
        keel_task_scope_guard_t scope;
        bool& destroyed;

        Guard(keel_local_sched_t* scheduler, bool& destroyed) : destroyed(destroyed) {
            check(keel_task_scope_guard_enter_local(&scope, scheduler, 0),
                  "could not create a TaskScope guard for native unwinding");
        }

        ~Guard() {
            check(!scope.scope && scope.result == -1,
                  "trap cleanup did not cancel and release the native TaskScope");
            check(keel_task_scope_guard_leave(&scope, KEEL_CLEANUP_NORMAL) == -1,
                  "TaskScope destructor did not preserve the trap cleanup result");
            destroyed = true;
        }
    };

    auto* scheduler = keel_local_sched_create(0);
    check(scheduler, "could not create native unwind TaskScope scheduler");
    auto* mark = keel_cleanup_top();
    const bool ok = keel_rt_isolate_call_unwind([](void* arg) -> int64_t {
        bool destroyed = false;
        try {
            Guard guard(static_cast<keel_local_sched_t*>(arg), destroyed);
            keel_trap_with_kind(KEEL_TRAP_KIND_EXPLICIT_PANIC, "trap inside native TaskScope");
            std::abort();
        } catch (const Trap&) {
            check(destroyed, "native trap must unwind the TaskScope guard before it is caught");
            return 0;
        }
    }, scheduler, [] { throw Trap{}; });
    check(!ok && keel_cleanup_top() == mark, "native TaskScope trap did not restore the caller's chain");
    keel_local_sched_destroy(scheduler);
}

void test_fixed_scope_callback_native_unwind() {
    struct CallbackFailure {};
    for (int race = 0; race < 2; ++race) {
        keel_task_scope_group_t group;
        keel_task_scope_group_init(&group, nullptr, 0);
        check(keel_task_scope_spawn(&group, [](keel_cancel_state_t*, void*, int64_t*) -> int {
            throw CallbackFailure{};
        }, nullptr) == 0, "could not admit a throwing callback");
        bool caught = false;
        try {
            if (race) keel_task_scope_race(&group, nullptr, nullptr);
            else keel_task_scope_join_all(&group);
        } catch (const CallbackFailure&) {
            caught = true;
        }
        check(caught && !group.tasks[0].finished, "scope dispatch must preserve native callback unwinding");
    }
}
} // namespace

int main() {
    test_task_scope_guard_native_unwind();
    test_fixed_scope_callback_native_unwind();
    return keel_test_rt_sync_c99_main();
}
]=] @ONLY)
target_sources(kova_rt_sync_tests PRIVATE "${CMAKE_CURRENT_BINARY_DIR}/rt_sync_native_unwind.cpp")
target_compile_definitions(kova_rt_sync_tests PRIVATE "$<$<COMPILE_LANGUAGE:C>:main=keel_test_rt_sync_c99_main>")
if(KOVA_STATIC_TOOLCHAIN AND CMAKE_SYSTEM_NAME STREQUAL "Linux")
    keel_apply_host_link_options(kova_rt_sync_tests)
endif()
kova_add_runtime_test(io_fs)
if(WIN32)
    kova_add_runtime_test(replace_missing)
endif()
if(CMAKE_SYSTEM_NAME STREQUAL "Linux")
    target_link_options(kova_rt_io_fs_tests PRIVATE
        LINKER:--wrap=keel_pal_fs_open_beneath
        LINKER:--wrap=keel_pal_fs_info_at
        LINKER:--wrap=keel_pal_fs_scan_borrowed)
endif()
kova_add_runtime_test(net_tls ${_keel_static_tls_target})
if(_keel_static_tls_target)
    # The DNS assertions need a resolver hook in a fully static executable.
    target_compile_definitions(kova_rt_net_tls_tests PRIVATE KEEL_TEST_STATIC_MUSL)
    target_link_options(kova_rt_net_tls_tests PRIVATE
        LINKER:--wrap=getaddrinfo
        LINKER:--wrap=freeaddrinfo)
endif()
if(NOT WIN32)
    kova_add_runtime_test(async_dns)
    set_target_properties(kova_rt_async_dns_tests PROPERTIES C_STANDARD 11 C_EXTENSIONS OFF)
    set_tests_properties(kova_rt_async_dns_tests PROPERTIES TIMEOUT 60)
endif()
kova_add_runtime_test(http_tls)
set_tests_properties(kova_rt_http_tls_tests PROPERTIES RUN_SERIAL TRUE)
# Share std.http's frame scanner with the native transport test harness.
set(_keel_http_frame_object "${CMAKE_CURRENT_BINARY_DIR}/http_frame${CMAKE_C_OUTPUT_EXTENSION}")
set(_keel_http_frame_library "${CMAKE_CURRENT_BINARY_DIR}/http_frame${CMAKE_SHARED_LIBRARY_SUFFIX}")
keel_source_path(_keel_http_frame "${CMAKE_CURRENT_SOURCE_DIR}/tests/rt_c99/http_frame")
set_property(DIRECTORY APPEND PROPERTY CMAKE_CONFIGURE_DEPENDS "${_keel_http_frame}")
set(_keel_http_frame_fixture "${_keel_http_frame}")
add_custom_command(
    OUTPUT "${_keel_http_frame_object}"
    BYPRODUCTS "${_keel_http_frame_library}"
    COMMAND "${CMAKE_COMMAND}" -E env
        "KEEL_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR}"
        "KEEL_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std"
        "${_keel_public_exe}" build "${_keel_http_frame_fixture}"
        --shared --release "--keep-obj=${_keel_http_frame_object}" -o "${_keel_http_frame_library}"
    DEPENDS kova "${_keel_stage1_exe}"
        "${_keel_http_frame_fixture}" ${_keel_std_sources}
    VERBATIM)
target_sources(kova_rt_http_tls_tests PRIVATE "${_keel_http_frame_object}")
kova_add_runtime_test(os_crypto)
kova_enable_csprng_fault_test(kova_rt_os_crypto_tests)
add_executable(kova_rt_os_crypto_prod_tests tests/rt_c99/test_rt_os_crypto.c)
set_target_properties(kova_rt_os_crypto_prod_tests PROPERTIES
    C_STANDARD ${_keel_runtime_test_c_standard} C_EXTENSIONS OFF)
kova_link_test_runtime(kova_rt_os_crypto_prod_tests)
keel_enable_warnings(kova_rt_os_crypto_prod_tests)
add_test(NAME kova_rt_os_crypto_prod_tests COMMAND kova_rt_os_crypto_prod_tests)
add_dependencies(kova_rt_os_crypto_tests kova_rt_os_crypto_prod_tests)
kova_add_runtime_test(core_mem)
kova_add_runtime_test(arena_dma_reclaim)
add_dependencies(kova_rt_arena_dma_reclaim_tests kova_rt_io_fs_tests)
set_tests_properties(kova_rt_arena_dma_reclaim_tests PROPERTIES TIMEOUT 30)
if(KEEL_NATIVE_SANITIZER_TESTS)
    add_executable(kova_rt_arena_dma_reclaim_sanitizers tests/rt_c99/test_rt_arena_dma_reclaim.c)
    kova_strip_sanitizer_musl_options(kova_rt_arena_dma_reclaim_sanitizers)
    set_target_properties(kova_rt_arena_dma_reclaim_sanitizers PROPERTIES
        C_STANDARD ${_keel_runtime_test_c_standard} C_EXTENSIONS OFF)
    kova_link_sanitizer_runtime(kova_rt_arena_dma_reclaim_sanitizers)
    add_dependencies(kova_rt_arena_dma_reclaim_tests kova_rt_arena_dma_reclaim_sanitizers)
    add_test(NAME kova_rt_arena_dma_reclaim_sanitizers COMMAND kova_rt_arena_dma_reclaim_sanitizers)
    set_tests_properties(kova_rt_arena_dma_reclaim_sanitizers PROPERTIES TIMEOUT 30 ENVIRONMENT
        "ASAN_OPTIONS=detect_leaks=1:halt_on_error=1;UBSAN_OPTIONS=halt_on_error=1;LSAN_OPTIONS=exitcode=23")
endif()
kova_add_runtime_test(mem_arena_obs)
kova_add_runtime_test(mem_arena_obs_conformance)
if(APPLE)
    target_link_options(kova_rt_mem_arena_obs_conformance_tests PRIVATE "LINKER:-dead_strip")
endif()
set_tests_properties(kova_rt_mem_arena_obs_conformance_tests PROPERTIES TIMEOUT 60)
add_library(kova_rt_mem_wasm_minimal_obj OBJECT runtime/native/rt_mem_storage.c)
set_target_properties(kova_rt_mem_wasm_minimal_obj PROPERTIES C_STANDARD 11 C_EXTENSIONS OFF)
target_include_directories(kova_rt_mem_wasm_minimal_obj PRIVATE
    "${CMAKE_CURRENT_SOURCE_DIR}/runtime/abi/include"
    "${CMAKE_CURRENT_SOURCE_DIR}/runtime/native")
target_compile_definitions(kova_rt_mem_wasm_minimal_obj PRIVATE KEEL_WASM_MINIMAL=1)
keel_enable_warnings(kova_rt_mem_wasm_minimal_obj)
add_executable(kova_rt_mem_wasm_minimal_obs_tests tests/rt_c99/test_rt_mem_wasm_minimal_obs.c)
set_target_properties(kova_rt_mem_wasm_minimal_obs_tests PROPERTIES
    C_STANDARD ${_keel_runtime_test_c_standard} C_EXTENSIONS OFF)
target_include_directories(kova_rt_mem_wasm_minimal_obs_tests PRIVATE
    "${CMAKE_CURRENT_SOURCE_DIR}/runtime/abi/include"
    "${CMAKE_CURRENT_SOURCE_DIR}/runtime/native")
target_compile_definitions(kova_rt_mem_wasm_minimal_obs_tests PRIVATE KEEL_WASM_MINIMAL=1)
keel_enable_warnings(kova_rt_mem_wasm_minimal_obs_tests)
add_dependencies(kova_rt_mem_wasm_minimal_obs_tests kova_rt_mem_wasm_minimal_obj)
add_test(NAME kova_rt_mem_wasm_minimal_obs_tests COMMAND kova_rt_mem_wasm_minimal_obs_tests)
kova_add_runtime_test(debug)
if(NOT KEEL_PREBUILT_RUNTIME_DIR)
    add_dependencies(kova kova_rt_debug_tests)
endif()
kova_add_runtime_test(stdio_flush_before_trap)

add_executable(kova_pal_windows_env_tests tests/test_pal_windows_env.c)
set_target_properties(kova_pal_windows_env_tests PROPERTIES C_STANDARD 99 C_EXTENSIONS OFF)
target_include_directories(kova_pal_windows_env_tests PRIVATE runtime/native)
keel_enable_warnings(kova_pal_windows_env_tests)
add_test(NAME kova_pal_windows_env_tests COMMAND kova_pal_windows_env_tests)

kova_add_runtime_test(collections)
kova_add_runtime_test(memops_simd)
target_include_directories(kova_rt_memops_simd_tests PRIVATE runtime/native)
kova_add_runtime_test(obs_stub kova_rt_obs_stub)
kova_enable_csprng_fault_test(kova_rt_obs_stub_tests)
add_dependencies(kova_rt_obs_stub_tests kova_rt_mem_arena_obs_tests kova_rt_mem_arena_obs_conformance_tests kova_rt_mem_wasm_minimal_obs_tests)
if(UNIX)
    add_executable(kova_rt_lightlock_tests
        tests/rt_c99/test_rt_lightlock.c
        runtime/native/rt_lightlock.c)
    set_target_properties(kova_rt_lightlock_tests PROPERTIES
        C_STANDARD 11 C_EXTENSIONS OFF)
    target_include_directories(kova_rt_lightlock_tests PRIVATE
        "${CMAKE_CURRENT_SOURCE_DIR}/runtime/native")
    target_compile_definitions(kova_rt_lightlock_tests PRIVATE KEEL_LIGHTLOCK_SKIP_BENCH=1)
    target_link_libraries(kova_rt_lightlock_tests PRIVATE Threads::Threads)
    keel_enable_warnings(kova_rt_lightlock_tests)
    add_test(NAME kova_rt_lightlock_tests COMMAND kova_rt_lightlock_tests)
    set_tests_properties(kova_rt_lightlock_tests PROPERTIES TIMEOUT 60)
endif()
if(UNIX)
    add_executable(kova_obs_log_export_tests runtime/obs/tests/log_export_test.c)
    if(CMAKE_SYSTEM_NAME STREQUAL "Linux")
        kova_link_test_runtime(kova_obs_log_export_tests)
    else()
        target_link_libraries(kova_obs_log_export_tests PRIVATE kova_rt_core kova_rt kova_rt_core kova_rt)
    endif()
    keel_enable_warnings(kova_obs_log_export_tests)
    add_test(NAME kova_obs_log_export_tests COMMAND kova_obs_log_export_tests)
    set_tests_properties(kova_obs_log_export_tests PROPERTIES TIMEOUT 30)
    add_dependencies(kova_rt_obs_stub_tests kova_obs_log_export_tests)
endif()
add_executable(kova_obs_task_envelope_tests runtime/obs/tests/task_envelope_test.c)
target_compile_features(kova_obs_task_envelope_tests PRIVATE c_std_11)
kova_link_test_runtime(kova_obs_task_envelope_tests)
if(NOT WIN32)
    target_link_libraries(kova_obs_task_envelope_tests PRIVATE Threads::Threads)
endif()
keel_enable_warnings(kova_obs_task_envelope_tests)
add_test(NAME kova_obs_task_envelope_tests COMMAND kova_obs_task_envelope_tests)
set_tests_properties(kova_obs_task_envelope_tests PROPERTIES TIMEOUT 30)
add_dependencies(kova_rt_obs_stub_tests kova_obs_task_envelope_tests)
if(TARGET kova_flight_recorder_tests)
    add_dependencies(kova_rt_obs_stub_tests kova_flight_recorder_tests)
endif()
if(TARGET kova-obsd)
    add_dependencies(kova_rt_obs_stub_tests kova-obsd)
endif()
if(TARGET kova_obsd_test_append_limit)
    add_dependencies(kova_rt_obs_stub_tests kova_obsd_test_append_limit)
endif()

# Legacy stackful coroutine stack-guard test (`tests/test_rt_stack_guard.c`) retired after
# commit 4b070ce47 removed stackful coroutine pools (`keel_coro_current_stack_limit() == 0`).

add_executable(kova_m23_task_arena_tests tests/rt_c99/test_m23_task_arena.c)
set_target_properties(kova_m23_task_arena_tests PROPERTIES C_STANDARD 11 C_EXTENSIONS OFF)
kova_link_test_runtime(kova_m23_task_arena_tests)
keel_apply_rpath(kova_m23_task_arena_tests)
keel_enable_warnings(kova_m23_task_arena_tests)
add_test(NAME kova_m23_task_arena_tests COMMAND kova_m23_task_arena_tests)
set_tests_properties(kova_m23_task_arena_tests PROPERTIES TIMEOUT 60)

add_executable(kova_kov2022_executor_probe tests/rt_c99/test_kov2022_executor_boundary.c)
set_target_properties(kova_kov2022_executor_probe PROPERTIES C_STANDARD 11 C_EXTENSIONS OFF)
kova_link_test_runtime(kova_kov2022_executor_probe)
keel_apply_rpath(kova_kov2022_executor_probe)
keel_enable_warnings(kova_kov2022_executor_probe)
add_test(NAME kova_kov2022_executor_runtime COMMAND kova_kov2022_executor_probe --self-test)
set_tests_properties(kova_kov2022_executor_runtime PROPERTIES TIMEOUT 120)

add_executable(kova_stackless_coro_tests tests/rt_c99/test_stackless_coro.c)
set_target_properties(kova_stackless_coro_tests PROPERTIES C_STANDARD ${_keel_runtime_test_c_standard} C_EXTENSIONS OFF)
kova_link_test_runtime(kova_stackless_coro_tests)
keel_apply_rpath(kova_stackless_coro_tests)
add_dependencies(kova_stackless_coro_tests kova)
keel_enable_warnings(kova_stackless_coro_tests)
file(MAKE_DIRECTORY "${CMAKE_CURRENT_BINARY_DIR}/stackless-coro-tests")
keel_source_path(_keel_coro_stackless_demo "${CMAKE_CURRENT_SOURCE_DIR}/tests/fixtures/coro_stackless_demo")
add_test(NAME kova_stackless_coro_tests
         COMMAND kova_stackless_coro_tests "${_keel_public_exe}"
                 "${_keel_coro_stackless_demo}"
         WORKING_DIRECTORY "${CMAKE_CURRENT_BINARY_DIR}/stackless-coro-tests")
# The Debug compiler runs the parity matrix and fallback fixtures serially.
set_tests_properties(kova_stackless_coro_tests PROPERTIES TIMEOUT 660)

if(KEEL_LINUX_CI_TEST_SHARDS)
    # Wall times rounded from CI run 47804971234. CTest starts heavier tests first.
    set_tests_properties(kova_ephemeral_probe_tests PROPERTIES COST 270)
    if(TEST kova_lint_check_tests)
        set_tests_properties(kova_lint_check_tests PROPERTIES COST 230)
    endif()
    set_tests_properties(kova_global_cache_tests PROPERTIES COST 195)
    if(TEST kova_build_system_native)
        set_tests_properties(kova_build_system_native PROPERTIES COST 130)
    endif()
    if(TEST kova_build_system_tests)
        set_tests_properties(kova_bootstrap_dependencies kova_build_system_tests PROPERTIES COST 95)
    else()
        set_tests_properties(kova_bootstrap_dependencies PROPERTIES COST 95)
    endif()
    set_tests_properties(kova_tooling_ffi_tests PROPERTIES COST 70)
    set_tests_properties(kova_doc_tool_tests kova_native_runtime_search PROPERTIES COST 55)
    if(TEST kova_wasm_layered_node_tests)
        set_tests_properties(kova_wasm_layered_node_tests PROPERTIES COST 70)
    endif()
    if(TEST kova_wasm_stdlib_tier2)
        set_tests_properties(kova_wasm_stdlib_tier2 PROPERTIES COST 55)
    endif()
    set_tests_properties(kova_emit_analysis_tests kova_live_compiler_opts kova_obs_manifest_gov_tests PROPERTIES COST 40)
    set_tests_properties(kova_pipeline_tests kova_stackless_coro_tests PROPERTIES COST 35)
    set_tests_properties(kova_debug_decode_tests kova_relocated_crypto_tests kova_llvm_perf_tests PROPERTIES COST 30)
    # This suite needs all four runner CPUs to stay inside its timeout.
    set_tests_properties(kova_cgu_codegen_tests PROPERTIES COST 25 PROCESSORS 4)
endif()

if(TEST kova_cgu_codegen_tests)
    # test_parallel_cache_and_execution asserts an incremental codegen
    # wall-clock budget and needs exclusive runner CPUs under ctest --parallel.
    set_tests_properties(kova_cgu_codegen_tests PROPERTIES RUN_SERIAL TRUE)
endif()

if(UNIX)
    # Keep generated test sources and their relative imports in the build tree.
    set(_keel_import_test_tmp "${CMAKE_CURRENT_BINARY_DIR}/import-test-tmp")
    file(MAKE_DIRECTORY "${_keel_import_test_tmp}")
    foreach(source_test IN ITEMS
            kova_stage1_check_snapshot kova_stackless_coro_tests
            kova_wasm_ai_split_e2e_tests kova_lint_check_tests)
        if(TEST ${source_test})
            set_property(TEST ${source_test} APPEND PROPERTY
                ENVIRONMENT "TMPDIR=${_keel_import_test_tmp}")
        endif()
    endforeach()
endif()

foreach(_keel_coro_verifier_case IN ITEMS harness harness_2 0 2)
    add_test(NAME kova_coro_verifier_${_keel_coro_verifier_case}
        COMMAND ${_keel_stage1_bootstrap_env}
            "${Python3_EXECUTABLE}" "${CMAKE_CURRENT_SOURCE_DIR}/tests/coro_verifier/run.py"
            "${_keel_coro_verifier_case}" "${_keel_public_exe}")
    set_tests_properties(kova_coro_verifier_${_keel_coro_verifier_case} PROPERTIES TIMEOUT 660)
endforeach()
set_tests_properties(kova_coro_verifier_harness kova_coro_verifier_harness_2 PROPERTIES TIMEOUT 1200)

# Active Zero-KIR / M22 / M23 / M24 / Direct AArch64 / Boundary Audit CTests.
add_test(NAME kova_stage1_boundary_audit
    COMMAND "${Python3_EXECUTABLE}" -B "${CMAKE_CURRENT_SOURCE_DIR}/scripts/audit_stage1_boundaries.py")
set_tests_properties(kova_stage1_boundary_audit PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}" TIMEOUT 60)

add_test(NAME wave053_pgo_s3
    COMMAND "${Python3_EXECUTABLE}" -B tests/wave053/pgo_s3/test_slice.py -v)
add_test(NAME kova_kpgo_train
    COMMAND "${Python3_EXECUTABLE}" -B tests/cli/test_kpgo_train.py -v)
add_test(NAME kova_kpgo_use
    COMMAND "${Python3_EXECUTABLE}" -B tests/cli/test_kpgo_use.py -v)
set_tests_properties(wave053_pgo_s3 kova_kpgo_train kova_kpgo_use PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    ENVIRONMENT "KOVA_BIN=${_keel_public_exe};KOVA_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KOVA_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std;KOVA_BUILD_DIR=${CMAKE_CURRENT_BINARY_DIR};KOVA_CGU_JOBS=2"
    LABELS "pgo" TIMEOUT 300)

add_test(NAME kova_http_outbound
    COMMAND "${Python3_EXECUTABLE}" -B -m unittest tests/cli/test_http_outbound.py)
set_tests_properties(kova_http_outbound PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    ENVIRONMENT "KOVA_BIN=${CMAKE_CURRENT_BINARY_DIR}/kova"
    TIMEOUT 180)

add_test(NAME kova_m22_zero_kir_build
    COMMAND "${Python3_EXECUTABLE}" -B -m unittest tests/cli/test_m22_zero_kir_build.py)
set_tests_properties(kova_m22_zero_kir_build PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    ENVIRONMENT "KOVA_BIN=${CMAKE_CURRENT_BINARY_DIR}/kova"
    TIMEOUT 180)

add_test(NAME kova_ui_nightly_regressions
    COMMAND "${Python3_EXECUTABLE}" -B -m unittest tests/cli/test_ui_nightly_regressions.py)
set_tests_properties(kova_ui_nightly_regressions PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    ENVIRONMENT "KOVA_BIN=${_keel_public_exe}"
    TIMEOUT 180)

add_test(NAME kova_kov2074_imported
    COMMAND "${Python3_EXECUTABLE}" -B tests/cli/test_kov2074.py Imported)
set_tests_properties(kova_kov2074_imported PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    ENVIRONMENT "KOVA_BIN=${_keel_public_exe};KOVA_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KOVA_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std;${_keel_library_conformance_env}"
    TIMEOUT 240)

add_test(NAME kova_kov2068_storage_cli
  COMMAND "${Python3_EXECUTABLE}" -B tests/cli/test_kov2068_storage.py "${_keel_public_exe}"
  WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}")
set_tests_properties(kova_kov2068_storage_cli PROPERTIES
  ENVIRONMENT "KOVA_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KOVA_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std;${_keel_library_conformance_env};${_keel_native_test_runtime_env}"
  TIMEOUT 180)

add_test(NAME kova_kov2069_manager_slots_cli
  COMMAND "${Python3_EXECUTABLE}" -B tests/cli/test_kov2069_manager_slots.py "${_keel_public_exe}"
  WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}")
set_tests_properties(kova_kov2069_manager_slots_cli PROPERTIES
  ENVIRONMENT "KOVA_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KOVA_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std;${_keel_native_test_runtime_env};${_keel_library_conformance_env}"
  TIMEOUT 180)

add_test(NAME kova_kov2071_batch_cli
  COMMAND "${Python3_EXECUTABLE}" -B tests/cli/test_kov2071_batch.py "${_keel_public_exe}"
  WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}")
set_tests_properties(kova_kov2071_batch_cli PROPERTIES
  ENVIRONMENT "KOVA_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KOVA_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std;${_keel_native_test_runtime_env};${_keel_library_conformance_env}"
  TIMEOUT 180)

add_test(NAME kova_kov2072_write_buf_cli
  COMMAND "${Python3_EXECUTABLE}" -B tests/cli/test_kov2072_write_buf.py "${_keel_public_exe}"
  WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}")
set_tests_properties(kova_kov2072_write_buf_cli PROPERTIES
  ENVIRONMENT "KOVA_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KOVA_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std;${_keel_native_test_runtime_env};${_keel_library_conformance_env}"
  TIMEOUT 180)

add_test(NAME kova_kov2072_page_bench_cli
  COMMAND "${Python3_EXECUTABLE}" -B tests/cli/test_kov2072_page_bench.py "${_keel_public_exe}"
  WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}")
set_tests_properties(kova_kov2072_page_bench_cli PROPERTIES
  ENVIRONMENT "KOVA_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KOVA_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std;${_keel_native_test_runtime_env};${_keel_library_conformance_env}"
  TIMEOUT 180)

add_test(NAME kova_kov2073_once_lock_cli
  COMMAND "${Python3_EXECUTABLE}" -B tests/cli/test_kov2073_once_lock.py "${_keel_public_exe}"
  WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}")
set_tests_properties(kova_kov2073_once_lock_cli PROPERTIES
  ENVIRONMENT "KOVA_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KOVA_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std;${_keel_library_conformance_env};${_keel_native_test_runtime_env}"
  TIMEOUT 180)

add_test(NAME kova_kov2104_cursor
    COMMAND "${_keel_public_exe}" test
        "${CMAKE_CURRENT_SOURCE_DIR}/tests/kov2104/cursor.kova")
set_tests_properties(kova_kov2104_cursor PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}" TIMEOUT 180
    ENVIRONMENT "KOVA_NO_CACHE=1;KOVA_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KOVA_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std;${_keel_library_conformance_env};${_keel_native_test_runtime_env}")

add_test(NAME kova_kov2104_ownership
    COMMAND "${_keel_public_exe}" test
        "${CMAKE_CURRENT_SOURCE_DIR}/tests/kov2104/owned/ownership.kova")
set_tests_properties(kova_kov2104_ownership PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}" TIMEOUT 180
    ENVIRONMENT "KOVA_NO_CACHE=1;KOVA_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KOVA_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std;${_keel_library_conformance_env};${_keel_native_test_runtime_env}")


add_test(NAME kova_manager_resource_flow
  COMMAND "${Python3_EXECUTABLE}" -B tests/cli/test_manager_resource_flow.py "${_keel_public_exe}"
  WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}")
set_tests_properties(kova_manager_resource_flow PROPERTIES
  ENVIRONMENT "${_keel_library_conformance_env};KOVA_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KOVA_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std"
  TIMEOUT 180)

add_test(NAME kova_safety_obligations
    COMMAND "${Python3_EXECUTABLE}" -B -m unittest discover -s tests/cli/safety-obligations)
set_tests_properties(kova_safety_obligations PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    ENVIRONMENT "KOVA_BIN=${_keel_public_exe}"
    TIMEOUT 90)

add_test(NAME kova_with_scoped_caps_and_sim
    COMMAND "${Python3_EXECUTABLE}" -B -m unittest tests/cli/test_with_scoped_caps_and_sim.py)
set_tests_properties(kova_with_scoped_caps_and_sim PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    ENVIRONMENT "KOVA_BIN=${_keel_public_exe}"
    TIMEOUT 300)

add_test(NAME kova_sim_replay_shrink_and_envelope
    COMMAND "${Python3_EXECUTABLE}" -B -m unittest tests/cli/test_sim_replay_shrink_and_envelope.py)
set_tests_properties(kova_sim_replay_shrink_and_envelope PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    ENVIRONMENT "KOVA_BIN=${_keel_public_exe}"
    TIMEOUT 300)

add_test(NAME kova_sync_visibility
    COMMAND "${Python3_EXECUTABLE}" -B -m unittest discover -s tests/cli/sync-visibility)
set_tests_properties(kova_sync_visibility PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}" TIMEOUT 30)
add_test(NAME kova_pooled_sync_edges
    COMMAND "${Python3_EXECUTABLE}" -B -m unittest discover -s tests/cli/pooled-sync)
set_tests_properties(kova_pooled_sync_edges PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    ENVIRONMENT "KOVA_BIN=${_keel_public_exe};KOVA_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std;KOVA_NO_CACHE=1"
    TIMEOUT 300)

add_test(NAME kova_herd7_aarch64_env_lock
    COMMAND "${Python3_EXECUTABLE}" -B -m unittest discover -s tests/cli/herd7-aarch64)
set_tests_properties(kova_herd7_aarch64_env_lock PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}" TIMEOUT 60)

add_test(NAME kova_herd7_atomic_litmus
    COMMAND "${Python3_EXECUTABLE}" -B tests/herd7/atomic/test_herd7_atomic_litmus.py)
set_tests_properties(kova_herd7_atomic_litmus PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}" TIMEOUT 30)

add_test(NAME kova_kov1939_herd7_oncelock
    COMMAND "${Python3_EXECUTABLE}" -B -m unittest tests/herd7/once_lock/test_oncelock_litmus.py)
set_tests_properties(kova_kov1939_herd7_oncelock PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    ENVIRONMENT "KOVA_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KOVA_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std"
    TIMEOUT 30)
add_test(NAME kova_herd7_locks
    COMMAND "${Python3_EXECUTABLE}" -B -m unittest discover -s tests/herd7/locks)
set_tests_properties(kova_herd7_locks PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}" TIMEOUT 30)

add_test(NAME kova_sim_bounded_conc_cancel
    COMMAND "${Python3_EXECUTABLE}" -B -m unittest tests/cli/test_sim_bounded_conc_cancel.py)
set_tests_properties(kova_sim_bounded_conc_cancel PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    ENVIRONMENT "KOVA_BIN=${_keel_public_exe}"
    TIMEOUT 300)

add_test(NAME kova_effects_core_5d_scc
    COMMAND "${Python3_EXECUTABLE}" -B "${CMAKE_CURRENT_SOURCE_DIR}/tests/cli/test_effects_core_5d_scc.py"
        "${_keel_public_exe}")
set_tests_properties(kova_effects_core_5d_scc PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    ENVIRONMENT "KOVA_BIN=${_keel_public_exe};PYTHONUTF8=1"
    TIMEOUT 300)

add_test(NAME kova_fixed_width_numeric_trap_matrix
    COMMAND ${Python3_EXECUTABLE} -B -m unittest discover
        -s tests/cli/fixed-width-numeric-trap-matrix)
set_tests_properties(kova_fixed_width_numeric_trap_matrix PROPERTIES
    WORKING_DIRECTORY ${CMAKE_CURRENT_SOURCE_DIR}
    ENVIRONMENT "KOVA_BIN=${_keel_public_exe};KOVA_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KOVA_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std"
    TIMEOUT 300)

add_test(NAME kova_kov1904_same_effect_business_trace
    COMMAND "${Python3_EXECUTABLE}" -B
        "${CMAKE_CURRENT_SOURCE_DIR}/tests/cli/test_kov1904_same_effect_business_trace.py"
        "${_keel_public_exe}")
set_tests_properties(kova_kov1904_same_effect_business_trace PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    ENVIRONMENT "KOVA_BIN=${_keel_public_exe};PYTHONUTF8=1"
    TIMEOUT 240)

add_test(NAME kova_fixed_int_semantics
    COMMAND "${Python3_EXECUTABLE}" -B -m unittest tests/cli/fixed-int-semantics/test_fixed_int_semantics.py)
set_tests_properties(kova_fixed_int_semantics PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    ENVIRONMENT "KOVA_BIN=${_keel_public_exe}"
    TIMEOUT 600)

if(APPLE AND CMAKE_SYSTEM_PROCESSOR MATCHES "arm64|aarch64")
    add_test(NAME kova_direct_aarch64_macos_e2e
        COMMAND "${Python3_EXECUTABLE}" -B -m unittest tests/cli/test_direct_aarch64_macos_e2e.py)
    set_tests_properties(kova_direct_aarch64_macos_e2e PROPERTIES
        WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
        ENVIRONMENT "KOVA_BIN=${CMAKE_CURRENT_BINARY_DIR}/kova"
        TIMEOUT 180)
endif()

add_test(NAME kova_m24_combined_e2e_mem
    COMMAND "${CMAKE_CURRENT_BINARY_DIR}/kova" run --sanitize=mem
        "${CMAKE_CURRENT_SOURCE_DIR}/tests/m24_combined_e2e_test.kova")
set_tests_properties(kova_m24_combined_e2e_mem PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}" TIMEOUT 120)

add_test(NAME kova_kov2018_qualified_imports_migration
    COMMAND "${Python3_EXECUTABLE}" -B -m unittest discover -s tests/cli/qualified-imports-migration)
set_tests_properties(kova_kov2018_qualified_imports_migration PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    ENVIRONMENT "KOVA_BIN=${_keel_public_exe};KOVA_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KOVA_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std"
    TIMEOUT 180)

add_test(NAME kova_nominal_identity_layout
    COMMAND "${Python3_EXECUTABLE}" -B -m unittest discover -s tests/cli/nominal-identity-layout)
set_tests_properties(kova_nominal_identity_layout PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    ENVIRONMENT "KOVA_BIN=${_keel_public_exe};KOVA_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KOVA_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std"
    TIMEOUT 180)

add_test(NAME kova_kov2077_match_evolution
    COMMAND "${Python3_EXECUTABLE}" -B -m unittest tests/cli/test_kov2077_match_evolution.py)
set_tests_properties(kova_kov2077_match_evolution PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    ENVIRONMENT "KOVA_BIN=${_keel_public_exe};KOVA_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KOVA_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std"
    TIMEOUT 180)

add_test(NAME kova_kov2079_kov2080_pattern_matching
    COMMAND "${Python3_EXECUTABLE}" -B -m unittest tests/cli/test_kov2079_kov2080_pattern_matching.py)
set_tests_properties(kova_kov2079_kov2080_pattern_matching PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    ENVIRONMENT "KOVA_BIN=${_keel_public_exe};KOVA_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KOVA_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std;PYTHONUTF8=1"
    TIMEOUT 240)

keel_source_path(_kova_kov2080_pattern_coverage_unit_test "${CMAKE_CURRENT_SOURCE_DIR}/tests/stage1_conformance/kov2080_pattern_coverage_unit_test")
add_test(NAME kova_kov2080_pattern_coverage_unit_tests
    COMMAND "${_keel_public_exe}" test "${_kova_kov2080_pattern_coverage_unit_test}" --opt=0)
set_tests_properties(kova_kov2080_pattern_coverage_unit_tests PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    ENVIRONMENT "KOVA_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KEEL_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KEEL_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std;KOVA_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std;${_keel_library_conformance_env}"
    TIMEOUT 120)

add_test(NAME kova_kov1791_borrowed_match_drop
    COMMAND "${Python3_EXECUTABLE}" -B -m unittest tests/cli/test_kov1791_borrowed_match_drop.py)
set_tests_properties(kova_kov1791_borrowed_match_drop PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    ENVIRONMENT "KOVA_BIN=${_keel_public_exe};KOVA_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KOVA_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std"
    TIMEOUT 180)

add_test(NAME kova_kov2097_collection_cost
    COMMAND "${Python3_EXECUTABLE}" -B -m unittest tests/cli/test_kov2097_collection_cost.py)
set_tests_properties(kova_kov2097_collection_cost PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    ENVIRONMENT "KOVA_BIN=${_keel_public_exe};KOVA_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KOVA_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std"
    TIMEOUT 180)

add_test(NAME kova_kov2098_vec_into_iter_o1
    COMMAND "${Python3_EXECUTABLE}" -B -m unittest tests/cli/test_kov2098_vec_into_iter_o1.py)
set_tests_properties(kova_kov2098_vec_into_iter_o1 PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    ENVIRONMENT "KOVA_BIN=${_keel_public_exe};KOVA_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KOVA_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std;KEEL_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std"
    TIMEOUT 300)

add_test(NAME kova_kov2099_iter_adapter_trace
    COMMAND "${Python3_EXECUTABLE}" -B -m unittest tests/cli/test_kov2099_iter_adapter_trace.py)
set_tests_properties(kova_kov2099_iter_adapter_trace PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    ENVIRONMENT "KOVA_BIN=${_keel_public_exe};KOVA_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KOVA_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std"
    TIMEOUT 240)

add_test(NAME kova_kov2100_sequence_iteration
    COMMAND "${Python3_EXECUTABLE}" -B -m unittest tests/cli/test_kov2100_sequence_iteration.py)
set_tests_properties(kova_kov2100_sequence_iteration PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    ENVIRONMENT "KOVA_BIN=${_keel_public_exe};KOVA_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KOVA_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std"
    TIMEOUT 420)

if(TARGET kova AND NOT _keel_compiler_only AND NOT CMAKE_CROSSCOMPILING)
    add_test(NAME kov2070_aggregate_construction
        COMMAND "${Python3_EXECUTABLE}" -B tests/object_storage/test_kov2070.py)
    set_tests_properties(kov2070_aggregate_construction PROPERTIES
        WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
        ENVIRONMENT "KOVA_BIN=${_keel_public_exe}"
        TIMEOUT 300)
endif()

add_test(NAME kova_kov1959_dma_inflight_cancel
    COMMAND "${Python3_EXECUTABLE}" -B
        "${CMAKE_CURRENT_SOURCE_DIR}/tests/object_storage/test_kov1959_dma_transfer.py")
set_tests_properties(kova_kov1959_dma_inflight_cancel PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}" TIMEOUT 240
    ENVIRONMENT "KOVA_BIN=${_keel_public_exe}")

add_test(NAME kova_kov1959_dma_transfer_adapter
    COMMAND "${_keel_public_exe}" run
        "${CMAKE_CURRENT_SOURCE_DIR}/tests/object_storage/kov1959_dma_transfer.kova"
        --sanitize=mem)
set_tests_properties(kova_kov1959_dma_transfer_adapter PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}" TIMEOUT 240)

add_test(NAME kova_kov1989_callback_matrix
    COMMAND "${Python3_EXECUTABLE}" -B -m unittest tests.cli.test_kov1989_callback_matrix)
set_tests_properties(kova_kov1989_callback_matrix PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    ENVIRONMENT "KOVA_BIN=${_keel_public_exe};KOVA_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KOVA_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std;PYTHONUTF8=1"
    TIMEOUT 300)

add_test(NAME kova_kov2147_mvs_same_source_snapshot_matrix
    COMMAND "${Python3_EXECUTABLE}" -B -m unittest tests/kov2147/test_matrix.py)
set_tests_properties(kova_kov2147_mvs_same_source_snapshot_matrix PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    ENVIRONMENT "KOVA_BIN=${_keel_public_exe};KOVA_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KOVA_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std;PYTHONUTF8=1;${_keel_library_conformance_env}"
    TIMEOUT 300)

add_test(NAME kova_kov1962_buf_memorywriter_views
    COMMAND "${Python3_EXECUTABLE}" -B -m unittest tests/cli/test_kov1962_buf_memorywriter_views.py)
set_tests_properties(kova_kov1962_buf_memorywriter_views PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    ENVIRONMENT "KOVA_BIN=${_keel_public_exe};KOVA_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KOVA_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std"
    TIMEOUT 180)

add_test(NAME kova_kov1896_closure_capture_escape
    COMMAND "${Python3_EXECUTABLE}" -B -m unittest tests/cli/test_kov1896_closure_capture_escape.py)
set_tests_properties(kova_kov1896_closure_capture_escape PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    ENVIRONMENT "KOVA_BIN=${_keel_public_exe};KOVA_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KOVA_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std"
    TIMEOUT 180)

add_test(NAME kova_kov2045_text_baseline
    COMMAND "${Python3_EXECUTABLE}" -B -m unittest tests/cli/test_kov2045_text_baseline.py)
set_tests_properties(kova_kov2045_text_baseline PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    ENVIRONMENT "KOVA_BIN=${_keel_public_exe};KOVA_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KOVA_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std"
    TIMEOUT 240)
add_test(NAME kova_kov2046_length_aware_text
    COMMAND "${Python3_EXECUTABLE}" -B -m unittest tests/cli/test_kov2046_length_aware_text.py)
set_tests_properties(kova_kov2046_length_aware_text PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    ENVIRONMENT "KOVA_BIN=${_keel_public_exe};KOVA_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KOVA_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std"
    TIMEOUT 240)
add_test(NAME kova_kov2046_length_aware_text_conformance
    COMMAND "${_keel_public_exe}" test "${CMAKE_CURRENT_SOURCE_DIR}/tests/conformance/kov2046_length_aware_text_eq_hash.kova")
set_tests_properties(kova_kov2046_length_aware_text_conformance PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    TIMEOUT 180)
add_test(NAME kova_kov2049_text_views
    COMMAND "${_keel_public_exe}" test "${CMAKE_CURRENT_SOURCE_DIR}/tests/conformance/kov2049_text_views.kova")
set_tests_properties(kova_kov2049_text_views PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    TIMEOUT 180)
add_test(NAME kova_kov2050_unicode_iteration
    COMMAND "${Python3_EXECUTABLE}" -B -m unittest -v tests/cli/test_kov2050_unicode_iteration.py)
set_tests_properties(kova_kov2050_unicode_iteration PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    ENVIRONMENT "KOVA_BIN=${_keel_public_exe};KOVA_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KOVA_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std"
    TIMEOUT 360)
add_test(NAME kova_std_unicode16_conformance
    COMMAND "${Python3_EXECUTABLE}" -B -m unittest -v tests/cli/test_std_unicode16_uax29.py)
set_tests_properties(kova_std_unicode16_conformance PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    ENVIRONMENT "KOVA_BIN=${_keel_public_exe};KOVA_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KOVA_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std"
    TIMEOUT 900)
add_test(NAME kova_kov1901_dyn_frame_liveness
    COMMAND "${Python3_EXECUTABLE}" -B -m unittest tests/cli/test_kov1901_dyn_frame_liveness.py)
set_tests_properties(kova_kov1901_dyn_frame_liveness PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    ENVIRONMENT "KOVA_BIN=${_keel_public_exe};KOVA_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KOVA_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std"
    TIMEOUT 360)

add_test(NAME kova_kov2107_closure_capture_env
    COMMAND "${Python3_EXECUTABLE}" -B -m unittest tests/cli/test_kov2107_closure_capture_env.py)
set_tests_properties(kova_kov2107_closure_capture_env PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    ENVIRONMENT "KOVA_BIN=${_keel_public_exe};KOVA_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KOVA_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std;${_keel_library_conformance_env}"
    TIMEOUT 180)

add_test(NAME kova_kov2110_capture_views_bmeta
    COMMAND "${_keel_public_exe}" run --opt=0
        "${CMAKE_CURRENT_SOURCE_DIR}/tests/stage1_conformance/kov2110_capture_views.kova")
set_tests_properties(kova_kov2110_capture_views_bmeta PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    ENVIRONMENT "KOVA_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KOVA_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std;${_keel_library_conformance_env}"
    TIMEOUT 600)


add_test(NAME kova_kov2111_once_diagnostics
    COMMAND "${Python3_EXECUTABLE}" -B -m unittest tests.cli.test_kov2111_once_cleanup.Diagnostics)
set_tests_properties(kova_kov2111_once_diagnostics PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    ENVIRONMENT "KOVA_BIN=${_keel_public_exe};KOVA_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KOVA_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std;KOVA_CLEANUP_VERIFY=1;${_keel_library_conformance_env}"
    TIMEOUT 600)

add_test(NAME kova_kov2112_closure_permissions
    COMMAND "${Python3_EXECUTABLE}" -B -m unittest tests.cli.test_kov2112_closure_transfer.Permissions)
set_tests_properties(kova_kov2112_closure_permissions PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    ENVIRONMENT "KOVA_BIN=${_keel_public_exe};KOVA_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KOVA_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std;${_keel_library_conformance_env}"
    TIMEOUT 360)

add_test(NAME kova_kov2113_callable_permissions
    COMMAND "${Python3_EXECUTABLE}" -B -m unittest tests.cli.test_kov2113_callable_erasure.Permissions)
set_tests_properties(kova_kov2113_callable_permissions PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    ENVIRONMENT "KOVA_BIN=${_keel_public_exe};KOVA_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KOVA_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std;${_keel_library_conformance_env}"
    TIMEOUT 360)

add_test(NAME kova_kov2114_manager_permissions
    COMMAND "${Python3_EXECUTABLE}" -B -m unittest tests.cli.test_kov2114_manager.Permissions)
set_tests_properties(kova_kov2114_manager_permissions PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    ENVIRONMENT "KOVA_BIN=${_keel_public_exe};KOVA_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KOVA_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std;${_keel_library_conformance_env}"
    TIMEOUT 360)

add_test(NAME kova_kov2113_callable_bmeta
    COMMAND "${_keel_public_exe}" run --opt=0
        "${CMAKE_CURRENT_SOURCE_DIR}/tests/stage1_conformance/kov2113_callable_bmeta.kova")
set_tests_properties(kova_kov2113_callable_bmeta PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    ENVIRONMENT "KOVA_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KOVA_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std;${_keel_library_conformance_env}"
    TIMEOUT 600)

set_property(TEST kova_kov1896_closure_capture_escape kova_kov2107_closure_capture_env
    kova_kov2108_closure_capture_auth kova_kov2109_callable_evaluation
    kova_kov2109_callable_permissions kova_kov2110_closure_views kova_kov2111_once_runtime kova_kov2111_once_diagnostics
    kova_kov2112_closure_worker
    kova_kov2112_closure_permissions kova_kov2113_callable_lifecycle
    kova_kov2113_callable_permissions kova_kov2113_callable_bmeta
    kova_kov2114_manager_protocol kova_kov2114_manager_permissions APPEND PROPERTY LABELS closure_capture)

add_test(NAME kova_kov2137_object_copy_ownership
    COMMAND "${Python3_EXECUTABLE}" -B -m unittest tests/cli/test_kov2137_object_copy_ownership.py)
set_tests_properties(kova_kov2137_object_copy_ownership PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    ENVIRONMENT "KOVA_BIN=${_keel_public_exe};KOVA_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KOVA_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std"
    TIMEOUT 300)

add_test(NAME kova_kov2138_copy_capability
    COMMAND "${Python3_EXECUTABLE}" -B -m unittest tests/cli/test_kov2138_copy_capability.py)
set_tests_properties(kova_kov2138_copy_capability PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    ENVIRONMENT "KOVA_BIN=${_keel_public_exe};KOVA_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KOVA_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std"
    TIMEOUT 300)

add_test(NAME kova_kov2139_explicit_clone
    COMMAND "${Python3_EXECUTABLE}" -B -m unittest tests/cli/test_kov2139_explicit_clone.py)
set_tests_properties(kova_kov2139_explicit_clone PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    ENVIRONMENT "KOVA_BIN=${_keel_public_exe};KOVA_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KOVA_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std"
    TIMEOUT 300)

# KOV-1990 bounded comptime/generic specialization budget: fixtures + benchmark evidence only.
# The suite drives KOVA_MONO_MAX_SPECS itself; the LLVM SDK is put on PATH only if present.
add_test(NAME kova_kov1990_bounded_comptime_budget
    COMMAND "${Python3_EXECUTABLE}" -B "${CMAKE_CURRENT_SOURCE_DIR}/tests/kov1990/test_kov1990_bounded_budget.py"
        "${_keel_public_exe}")
set_tests_properties(kova_kov1990_bounded_comptime_budget PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    ENVIRONMENT "KOVA_BIN=${_keel_public_exe};KOVA_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KOVA_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std;KEEL_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std"
    TIMEOUT 600)

add_test(NAME kova_kov1792_borrowed_escapes
    COMMAND "${Python3_EXECUTABLE}" -B -m unittest tests/cli/test_kov1792_borrowed_escapes.py)
set_tests_properties(kova_kov1792_borrowed_escapes PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    ENVIRONMENT "KOVA_BIN=${_keel_public_exe};KOVA_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KOVA_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std"
    TIMEOUT 180)

add_test(NAME kova_iter_inference_baseline
    COMMAND "${Python3_EXECUTABLE}" -B -m unittest discover -s tests/cli/iter-inference-baseline)
set_tests_properties(kova_iter_inference_baseline PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    ENVIRONMENT "KOVA_BIN=${_keel_public_exe};KOVA_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KOVA_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std"
    TIMEOUT 180)

add_test(NAME kova_kov1977_construction_bypass_matrix
    COMMAND "${Python3_EXECUTABLE}" -B -m unittest discover -s tests/cli/construction-bypass-matrix)
set_tests_properties(kova_kov1977_construction_bypass_matrix PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    ENVIRONMENT "KOVA_BIN=${_keel_public_exe};KOVA_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KOVA_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std"
    TIMEOUT 180)

add_test(NAME kova_kov1981_first_party_newtype_derive_pilot
    COMMAND "${Python3_EXECUTABLE}" -B
        "${CMAKE_CURRENT_SOURCE_DIR}/tests/cli/first-party-newtype-derive-pilot/test_first_party_newtype.py"
        "${_keel_public_exe}")
set_tests_properties(kova_kov1981_first_party_newtype_derive_pilot PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    ENVIRONMENT "KOVA_BIN=${_keel_public_exe};KOVA_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KOVA_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std"
    TIMEOUT 240)

add_test(NAME kova_rfc0033_derive_aspect_codec
    COMMAND "${Python3_EXECUTABLE}" -B "${CMAKE_CURRENT_SOURCE_DIR}/tests/cli/test_rfc0033.py"
        "${_keel_public_exe}")
set_tests_properties(kova_rfc0033_derive_aspect_codec PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    ENVIRONMENT "KOVA_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KOVA_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std"
    TIMEOUT 240)

add_test(NAME kova_kov1791_1792_borrow_drop_runtime
    COMMAND "${_keel_public_exe}" test --sanitize=mem
        "${CMAKE_CURRENT_SOURCE_DIR}/tests/conformance/kov1791_1792_borrow_drop_runtime_test.kova")
set_tests_properties(kova_kov1791_1792_borrow_drop_runtime PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    ENVIRONMENT "KOVA_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KOVA_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std"
    TIMEOUT 180)

if(UNIX)
    add_test(NAME kova_web_sqlite_service_e2e
        COMMAND "${Python3_EXECUTABLE}" -B "${CMAKE_CURRENT_SOURCE_DIR}/examples/web_sqlite_service/verify_e2e.py")
    set_tests_properties(kova_web_sqlite_service_e2e PROPERTIES
        WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
        ENVIRONMENT "KOVA_BIN=${CMAKE_CURRENT_BINARY_DIR}/kova"
        TIMEOUT 180)
endif()

add_test(NAME kova_update_toolchain_tests
    COMMAND "${Python3_EXECUTABLE}" -B -m unittest tests/cli/test_kova_update_toolchain.py)
set_tests_properties(kova_update_toolchain_tests PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    ENVIRONMENT "KOVA_BIN=${_keel_public_exe}"
    TIMEOUT 180)

keel_source_path(_kova_host_test_runner_test "${CMAKE_CURRENT_SOURCE_DIR}/tests/stage1_conformance/host_test_runner_test")
add_test(NAME kova_host_test_runner_tests
    COMMAND "${_keel_public_exe}" test "${_kova_host_test_runner_test}" --opt=0)
set_tests_properties(kova_host_test_runner_tests PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    ENVIRONMENT "KOVA_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KEEL_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KEEL_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std;KOVA_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std;KOVA_CGU_JOBS=1;KOVA_QUERY_JOBS=1;KEEL_CGU_JOBS=1;${_keel_library_conformance_env}"
    RUN_SERIAL TRUE
    TIMEOUT 600)

keel_source_path(_kova_driver_link_args_test "${CMAKE_CURRENT_SOURCE_DIR}/tests/stage1_conformance/driver_link_args_test")
add_test(NAME kova_driver_link_args_tests
    COMMAND "${_keel_public_exe}" test "${_kova_driver_link_args_test}" --opt=0)
set_tests_properties(kova_driver_link_args_tests PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    ENVIRONMENT "KOVA_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KEEL_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KEEL_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std;KOVA_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std;KEEL_CGU_COUNT=${KOVA_BOOTSTRAP_CGU_COUNT};KOVA_CGU_JOBS=1;KOVA_QUERY_JOBS=1;KEEL_CGU_JOBS=1;${_keel_library_conformance_env}"
    RUN_SERIAL TRUE
    TIMEOUT 600)

keel_source_path(_kova_host_platform_test "${CMAKE_CURRENT_SOURCE_DIR}/tests/stage1_conformance/host_platform_test")
add_test(NAME kova_host_platform_tests
    COMMAND "${_keel_public_exe}" test "${_kova_host_platform_test}" --opt=0)
set_tests_properties(kova_host_platform_tests PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    ENVIRONMENT "KOVA_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KEEL_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KEEL_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std;KOVA_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std;KEEL_CGU_COUNT=${KOVA_BOOTSTRAP_CGU_COUNT};KOVA_CGU_JOBS=1;KOVA_QUERY_JOBS=1;KEEL_CGU_JOBS=1;${_keel_library_conformance_env}"
    RUN_SERIAL TRUE
    TIMEOUT 600)

keel_source_path(_kova_host_project_build_manifest_test "${CMAKE_CURRENT_SOURCE_DIR}/tests/stage1_conformance/host_project_build_manifest_test")
add_test(NAME kova_host_project_build_manifest_tests
    COMMAND "${_keel_public_exe}" test "${_kova_host_project_build_manifest_test}" --opt=0)
set_tests_properties(kova_host_project_build_manifest_tests PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    ENVIRONMENT "KOVA_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KEEL_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KEEL_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std;KOVA_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std;KEEL_CGU_COUNT=${KOVA_BOOTSTRAP_CGU_COUNT};KOVA_CGU_JOBS=1;KOVA_QUERY_JOBS=1;KEEL_CGU_JOBS=1;${_keel_library_conformance_env}"
    RUN_SERIAL TRUE
    TIMEOUT 600)

if(UNIX)
    add_test(NAME kova_w22_symlink_tmpdir_build_tests
        COMMAND "${Python3_EXECUTABLE}" -B -m unittest tests/cli/test_w22_symlink_tmpdir_build.py)
    set_tests_properties(kova_w22_symlink_tmpdir_build_tests PROPERTIES
        WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
        ENVIRONMENT "KOVA_BIN=${_keel_public_exe}"
        TIMEOUT 300)
endif()

if(UNIX)
    add_test(NAME kova_dev_tests
        COMMAND "${Python3_EXECUTABLE}" -B -m unittest tests/cli/test_kova_dev.py)
    set_tests_properties(kova_dev_tests PROPERTIES
        WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
        ENVIRONMENT "KOVA_BIN=${_keel_public_exe}"
        RUN_SERIAL TRUE
        TIMEOUT 300)
endif()

add_test(NAME kova_inspect_profile_tests
    COMMAND "${Python3_EXECUTABLE}" -B "${CMAKE_CURRENT_SOURCE_DIR}/tests/migrated_l3/test_lint_check.py"
        "${_keel_public_exe}" -k=profile)
set_tests_properties(kova_inspect_profile_tests PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    TIMEOUT 120)

add_test(NAME kova_kov1968_query_api_contracts_tests
    COMMAND "${Python3_EXECUTABLE}" -B -m unittest tests/cli/test_kov1968_query_api_contracts.py)
set_tests_properties(kova_kov1968_query_api_contracts_tests PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    ENVIRONMENT "KOVA_BIN=${_keel_public_exe};PYTHONUTF8=1"
    TIMEOUT 300)

add_test(NAME kova_kov1984_domain_query
    COMMAND "${Python3_EXECUTABLE}" -B -m unittest tests.cli.test_kov1984_domain_query)
add_test(NAME kova_kov1979_const_parity
    COMMAND "${Python3_EXECUTABLE}" -B -m unittest
        tests.cli.test_kov1979_const_parity.ConstParity.test_constant_and_dynamic_results_match_at_both_optimization_levels)
add_test(NAME kova_kov1979_const_diagnostics
    COMMAND "${Python3_EXECUTABLE}" -B -m unittest
        tests.cli.test_kov1979_const_parity.ConstParity.test_only_explicitly_required_invalid_value_is_rejected
        tests.cli.test_kov1979_const_parity.ConstParity.test_evaluation_budget_diagnostic_is_distinct_from_invalid_input)
set_tests_properties(kova_kov1984_domain_query kova_kov1979_const_parity kova_kov1979_const_diagnostics PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    ENVIRONMENT "KOVA_BIN=${_keel_public_exe};PYTHONUTF8=1"
    TIMEOUT 300)

add_test(NAME kova_workspace_api_index_recipes_tests
    COMMAND "${Python3_EXECUTABLE}" -B -m unittest tests/cli/test_workspace_api_index_recipes.py)
set_tests_properties(kova_workspace_api_index_recipes_tests PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    ENVIRONMENT "KOVA_BIN=${_keel_public_exe};PYTHONUTF8=1"
    TIMEOUT 300)

add_test(NAME kova_substitutability_semantic_diff_tests
    COMMAND "${Python3_EXECUTABLE}" -B "${CMAKE_CURRENT_SOURCE_DIR}/tests/cli/test_substitutability_semantic_diff.py"
        "${_keel_public_exe}")
set_tests_properties(kova_substitutability_semantic_diff_tests PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    ENVIRONMENT "KOVA_BIN=${_keel_public_exe};PYTHONUTF8=1"
    TIMEOUT 300)

keel_source_path(_kova_driver_inspect_test "${CMAKE_CURRENT_SOURCE_DIR}/tests/stage1_conformance/driver_inspect_test")
add_test(NAME kova_driver_inspect_tests
    COMMAND "${_keel_public_exe}" test "${_kova_driver_inspect_test}" --opt=0)
set_tests_properties(kova_driver_inspect_tests PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    ENVIRONMENT "KOVA_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KEEL_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KEEL_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std;KOVA_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std;KOVA_CGU_JOBS=1;KOVA_QUERY_JOBS=1;KEEL_CGU_JOBS=1;${_keel_library_conformance_env}"
    RUN_SERIAL TRUE
    TIMEOUT 600)

add_test(NAME kova_kov1588_implementation_task
    COMMAND "${Python3_EXECUTABLE}" -B -m unittest -v tests/cli/test_kov1588_implementation_task.py)
set_tests_properties(kova_kov1588_implementation_task PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    ENVIRONMENT "KOVA_BIN=${_keel_public_exe};PYTHONUTF8=1"
    TIMEOUT 300)

add_test(NAME kova_kov2023_blocking_vs_suspend_protocol
    COMMAND "${Python3_EXECUTABLE}" -B -m unittest -v tests/cli/test_kov2023_blocking_vs_suspend_protocol.py)
set_tests_properties(kova_kov2023_blocking_vs_suspend_protocol PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    ENVIRONMENT "KOVA_BIN=${_keel_public_exe};PYTHONUTF8=1"
    TIMEOUT 300)

foreach(_fwb_suite IN ITEMS
    assoc_and_query
    std_api_governance
    cache_and_lock
    backend_and_arith
    noninterference)
    add_test(NAME kova_final_wave_b_${_fwb_suite}
        COMMAND "${Python3_EXECUTABLE}" -B -m unittest -v tests/cli/test_final_wave_b_${_fwb_suite}.py)
    set_tests_properties(kova_final_wave_b_${_fwb_suite} PROPERTIES
        WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
        ENVIRONMENT "KOVA_BIN=${_keel_public_exe};PYTHONUTF8=1"
        TIMEOUT 300)
endforeach()

keel_source_path(_kova_call_protocol_classifier_test "${CMAKE_CURRENT_SOURCE_DIR}/tests/stage1_conformance/call_protocol_classifier_test")
add_test(NAME kova_call_protocol_classifier_tests
    COMMAND "${_keel_public_exe}" test "${_kova_call_protocol_classifier_test}" --opt=0)
set_tests_properties(kova_call_protocol_classifier_tests PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    ENVIRONMENT "KOVA_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KEEL_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KEEL_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std;KOVA_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std;${_keel_library_conformance_env}"
    TIMEOUT 300)

add_test(NAME kova_pack1_stackless_reclaim_admission
    COMMAND "${Python3_EXECUTABLE}" -B -m unittest -v tests/cli/test_pack1_stackless_reclaim_admission.py)
set_tests_properties(kova_pack1_stackless_reclaim_admission PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    ENVIRONMENT "KOVA_BIN=${_keel_public_exe};KOVA_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std;KOVA_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};PYTHONUTF8=1"
    TIMEOUT 300)

add_test(NAME kova_obs_profile_cli_tests
    COMMAND "${Python3_EXECUTABLE}" -B -m unittest tests/cli/test_kova_obs_profile.py)
add_test(NAME kova_obs_bundle_profile_tests
    COMMAND "${Python3_EXECUTABLE}" -B tests/obs053/s1/test_profile.py)
set_tests_properties(kova_obs_profile_cli_tests kova_obs_bundle_profile_tests PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    ENVIRONMENT "KOVA_BIN=${_keel_public_exe};KOVA_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std;KOVA_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR}"
    TIMEOUT 300)

add_test(NAME kova_numeric_boundaries_tests
    COMMAND "${Python3_EXECUTABLE}" -B -m unittest tests/tooling/numeric-boundaries/test_numeric_boundaries.py)
set_tests_properties(kova_numeric_boundaries_tests PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    TIMEOUT 120)

add_test(NAME kova_annotation_permissions
    COMMAND "${Python3_EXECUTABLE}" -B -m unittest tests/cli/annotation-permissions/test_annotation_permissions.py)
set_tests_properties(kova_annotation_permissions PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    ENVIRONMENT "KOVA_BIN=${_keel_public_exe};KOVA_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std;KOVA_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR}"
    TIMEOUT 300)

add_test(NAME kova_sql_custom_annotations_noninterference
    COMMAND "${Python3_EXECUTABLE}" -B "${CMAKE_CURRENT_SOURCE_DIR}/tests/cli/sql-custom-annotations-noninterference/test_sql_custom_annotations_noninterference.py"
        "${_keel_public_exe}")
set_tests_properties(kova_sql_custom_annotations_noninterference PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    ENVIRONMENT "KOVA_BIN=${_keel_public_exe};KOVA_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std;KOVA_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KOVA_INSTALLED_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KEEL_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KEEL_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std;KEEL_INSTALLED_ROOT=${CMAKE_CURRENT_SOURCE_DIR}"
    TIMEOUT 900)

keel_source_path(_kova_obs_profile_unit_test "${CMAKE_CURRENT_SOURCE_DIR}/tests/obs/kova_obs_profile_test")
add_test(NAME kova_obs_profile_unit_tests
    COMMAND "${_keel_public_exe}" test "${_kova_obs_profile_unit_test}" --opt=0)
set_tests_properties(kova_obs_profile_unit_tests PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    ENVIRONMENT "KEEL_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KOVA_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KEEL_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std;KOVA_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std;${_keel_library_conformance_env}"
    TIMEOUT 120)

add_test(NAME kova_manager_lifecycle_witness
    COMMAND "${Python3_EXECUTABLE}" -B -m unittest -v tests/cli/test_kova_manager_lifecycle_witness.py)
set_tests_properties(kova_manager_lifecycle_witness PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    ENVIRONMENT "KOVA_BIN=${_keel_public_exe}"
    TIMEOUT 180)

add_test(NAME kova_dual_manager_witness
    COMMAND "${Python3_EXECUTABLE}" -B -m unittest -v tests/cli/test_kova_dual_manager_witness.py)
set_tests_properties(kova_dual_manager_witness PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    ENVIRONMENT "KOVA_BIN=${_keel_public_exe}"
    TIMEOUT 180)


add_test(NAME kova_kov1798_std_w0801
    COMMAND "${Python3_EXECUTABLE}" -B -m unittest tests/test_kov1798_std_w0801.py)
set_tests_properties(kova_kov1798_std_w0801 PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    ENVIRONMENT "KOVA_BIN=${_keel_public_exe};KOVA_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std;KEEL_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std"
    TIMEOUT 120)

foreach(_gfwa_suite IN ITEMS
    ownership
    verify_loop
    domain_modeling
    obligations_cache
    signoff_parity)
    add_test(NAME cli_final_wave_a_${_gfwa_suite}
        COMMAND "${Python3_EXECUTABLE}" -B -m unittest -v
            tests/cli/test_final_wave_a_${_gfwa_suite}.py)
    set_tests_properties(cli_final_wave_a_${_gfwa_suite} PROPERTIES
        WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
        ENVIRONMENT "KOVA_BIN=${_keel_public_exe};KOVA_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KOVA_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std;KEEL_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KEEL_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std;PYTHONPATH=${CMAKE_CURRENT_SOURCE_DIR}/tests/cli;PYTHONUTF8=1"
        TIMEOUT 300)
endforeach()

if(NOT KOVA_ENABLE_LEGACY_KIR_CTESTS)
    set(_kova_zerokir_active_ctests
        ${_kova_verify_tests}
        ${_kova_vt_probe_targets}
        kova_kov2144_copy_cost_cli
        kova_kov2144_copy_cost_o0
        kova_kov2144_copy_cost_o2
        kova_kov2062_comparison_check
        kova_kov2062_comparison_run
        kova_comparison_query_evidence
        kova_comparison_lint_evidence
        kova_comparison_reject
        kova_comparison_dispatch
        kova_kov1913_worktree_handoff
        kova_kov1797_1798_check_generics_test_dx
        kova_eq_cmp_hash_laws
        kova_eq_cmp_hash_law_replay
        kova_comptime_check_extensions
        kova_btree_ord_migration_unit
        kova_btree_ord_migration
        kova_kov1969_http_deadline_retry
        kova_noncopy_slice_views
        kova_kov2037_std_counts
        kova_kov2047_utf8_boundaries
        kova_kov2058_eq_hash_collections
        kova_kov2058_hash_key_contracts
        kova_kov2058_bootstrap_key_probe
        kova_kov2048_string
        kova_kov1971_first_party_pilot
        kova_uninit_arith_fastmath
        kova_share_generics_numeric
        kova_fast_dot_measure
        kova_kov2067_default_sources
        kova_kov1982_contract_boundary
        kova_kov2001_ownership_verify_boundary
        kova_kov2005_resource_identity_facts
        kova_kov2120_cross_pkg_readonly_facts
        kova_kov2121_ordinary_protocol_rules
        kova_kov2123_evidence_separation
        kova_kov2124_2128_framework_verify
        kova_kov2143_cross_pkg_ownership_invalidation
        kova_stage1_boundary_audit
        kova_p1_pack3_positional_test
        kova_p1_pack3_iteration_test
        kova_p1_pack3_closures_test
        kova_p1_pack3_manager_test
        kova_p1_pack3_mvs_test
        kova_http_outbound
        kova_m22_zero_kir_build
        kova_herd7_aarch64_env_lock
        kova_herd7_m1_inventory
        kova_kov1939_herd7_oncelock
        kova_herd7_locks
        kova_ui_nightly_regressions
        kova_with_scoped_caps_and_sim
        kova_sim_replay_shrink_and_envelope
        kova_sim_bounded_conc_cancel
        kova_fixed_int_semantics
        kova_fixed_width_numeric_trap_matrix
        kova_kov1916_semantic_diff
        kova_kov2098_vec_into_iter_o1
        kova_kov2098_vec_into_iter_o1_sanitize
        kova_kov2099_iter_adapter_trace
        kova_kov2103_iter_chain
        kova_kov2103_method_candidates
        kova_kov2100_sequence_iteration
        kova_kov2102_map_set_iteration
        kov2070_aggregate_construction
        kova_kov1959_dma_inflight_cancel
        kova_kov1959_dma_transfer_adapter
        kova_sim_bounded_conc_cancel_unit
        kova_kov1794_const_match
        kova_kov2035_numeric_typing
        kova_kov2036_numeric_conversions
        kova_kov2039_strict_numeric
        kova_kov1796_sync_hof_recursion
        kova_direct_aarch64_macos_e2e
        kova_m24_combined_e2e_mem
        kova_kov2077_match_evolution
        kova_kov2079_kov2080_pattern_matching
        kova_kov2080_pattern_coverage_unit_tests
        kova_kov2081_match_ownership
        kova_kov2081_match_cancel
        kova_kov2081_match_cleanup
        kova_kov2083_match_parity
        kova_kov2083_match_cancel
        kova_kov1791_borrowed_match_drop
        kova_kov1792_borrowed_escapes
        kova_kov2137_object_copy_ownership
        kova_official_offline_pkg_discovery_kov1826
        kova_offline_package_identity_kov2024
        kova_kov2082_open_access_cli
        kova_kov2082_open_access
        kova_kov2078_openness_cli
        kova_kov2078_openness
        kova_kov2032_r22_handoff
        kova_kov2032_locked_replay
        kova_kov1918_upgrade_report
        kova_kov1918_offline_upgrade
        kova_kov1956_shared_handle_page_guard
        kova_kov1958_retained_storage
        kova_kov2138_copy_capability
        kova_kov2139_explicit_clone
        kova_kov2057_hash_stream
        kova_eq_cmp_hash_derives
        kova_derive_expansion_provenance
        kova_kov1990_bounded_comptime_budget
        kova_kov1981_first_party_newtype_derive_pilot
        kova_rfc0033_derive_aspect_codec
        kova_kov1791_1792_borrow_drop_runtime
        kova_web_sqlite_service_e2e
        kova_update_toolchain_tests
        kova_kov1797_1798_check_generics_test_dx
        kova_kov1798_std_w0801
        kova_host_test_runner_tests
        kova_driver_link_args_tests
        kova_host_platform_tests
        kova_host_project_build_manifest_tests
        kova_w22_symlink_tmpdir_build_tests
        kova_herd7_atomic_litmus
        kova_dev_tests
        kova_inspect_profile_tests
        kova_pack1_stackless_reclaim_admission
        kova_obs_profile_cli_tests
        kova_obs_bundle_profile_tests
        kova_obs_profile_unit_tests
        kova_kov1968_query_api_contracts_tests
        kova_kov1984_domain_query
        kova_kov1979_const_parity
        kova_kov1979_const_diagnostics
        kova_workspace_api_index_recipes_tests
        kova_substitutability_semantic_diff_tests
        kova_driver_inspect_tests
        kova_kov1588_implementation_task
        kova_kov2023_blocking_vs_suspend_protocol
        kova_final_wave_b_assoc_and_query
        kova_final_wave_b_std_api_governance
        kova_final_wave_b_cache_and_lock
        kova_final_wave_b_backend_and_arith
        kova_final_wave_b_noninterference
        kova_call_protocol_classifier_tests
        kova_lint_batch_arena_reclaim
        kova_llvm_probestack_loopmd
        kova_llvm_zero_ll_stage23_bootstrap
        kova_cgu_shard_direct_fallback
        kova_rt_abi_parity_checker
        kova_llvm_bridge_abi_tests
        kova_llvm_attrs_effects
        kova_llvm_bridge_worker_cache
        kova_llvm_stack_lifetimes
        kova_llvm_range_nsw_assume
        kova_cli_sanitizer_e2e_kov1705
        kova_stage2_no_stage0
        kova_diagnostic_registry
        kova_effect_report_cli
        kova_effect_diff_escape_hatches
        kova_public_effect_compat
        kova_inferred_vs_public_effect_promises
        kova_effects_hof_trait_ffi_xpkg
        kova_kov2091_positional_calls
        kova_kov2091_positional_calls_cli
        kova_kov2093_call_roles
        kova_kov2109_callable_evaluation
        kova_kov2109_callable_permissions

        kova_kov2092_transfer
        kova_kov2092_suspend
        kova_kov2092_snapshot
        kova_kov2147_mvs_same_source_snapshot_matrix
        kova_kov2148_call_access
        kova_kov2148_call_access_cli
        kova_kov2149_copy_snapshot_o0
        kova_kov2149_copy_snapshot_o2
        kova_kov2149_argument_order_llvm_o0
        kova_kov2149_argument_order_llvm_o2
        kova_kov2149_argument_order_direct_cbpir
        kova_indirect_mut_slice
        kova_string_update
        kova_kov2108_closure_capture_auth
        kova_kov2110_closure_views
        kova_kov2110_capture_views_bmeta
        kova_kov2111_once_runtime
        kova_kov2111_once_diagnostics
        kova_kov2112_closure_worker
        kova_kov2112_closure_permissions
        kova_kov2113_callable_lifecycle
        kova_kov2113_callable_permissions
        kova_kov2113_callable_bmeta
        kova_kov2114_manager_protocol
        kova_kov2114_manager_permissions
        kova_kov2142_place_replacement_cleanup
        kova_kov1994_scoped_cb_contract
        kova_kov1994_ordinary_pkg_par_callbacks
        kova_kov2022_executor_boundary
        kova_kov2022_executor_runtime
        kova_effects_core_5d_scc
        kova_kov1904_same_effect_business_trace
        kova_std_http_wire_demo
        kova_lsp_semantic_tokens_positions
        kova_fmt_layout_and_imports_regressions
        kova_fmt_w23_regressions
        kova_lsp_batch_multiline_and_pruning
        kova_rt_atomic_nosuspend
        kova_rt_sys_posix
        kova_rt_mem_arena_frozen_slot
        kova_rt_coro_stack_carrier
        kova_rt_sched_steal_timer_park
        kova_rt_sync_mutex_sem_channel
        kova_sync_guard_short_circuit
        kova_rt_obs_event_ledger
        kova_live_provider_adapter
        kova_p1_65_samples
        kova_p1_66_joint_acceptance
        kova_incident_bundle
        kova_incident_bundle_persist
        kova_replay_capsule
        kova_incident_consumer_adapter
        kova_cgu_partition
        kova_link_action_input
        kova_remote_cost_selector_kernel
        kova_bundle_range_index
        kova_trust_domain_kernel
        kova_wasm_loader_node_tests
        kova_wasm_trace_recorder_tests
        kova_governance_cli_tests
        kova_ed25519_tests
        kova_tool_dispatch_tests
        kova_hotpatch_v2
        kova_rt_wasm_json_tests
        kova_obs_header_tests
        kova_obs_ring_tests
        kova_obs_safepoint_tests
        kova_obs_pool_tests
        kova_obs_rotation_tests
        kova_obs_persistence_tests
        kova_obs_clock_tests
        kova_rt_sched_pressure_tests
        kova_rt_sched_deque_tests
        kova_rt_sched_timer_tests
        kova_rt_timer_heap_tests
        kova_rt_pal_io_fswatch_tests
        kova_rt_http_tls_tests
        kova_rt_select_cancel
        kova_kov1997_goosedb_numeric_perf
        kova_kov2012_goosedb_view
        kova_kov2013_goosedb_scan
        kova_kov2014_ui_cross_generation
        kova_kov2006_agent_parity
        kova_kov2116_fastlanes
        kova_kov2116_closure_evidence
        kova_kov2149_copy_snapshot_o0
        kova_kov2149_copy_snapshot_o2
        kova_kov2149_argument_order_llvm_o0
        kova_kov2149_argument_order_llvm_o2
        kova_kov2149_argument_order_direct_cbpir
        kova_kov2043_goosedb_batch_index
        kova_kov2025_dev_ci_release_matrix
        kova_kov2087_pattern_coverage_oracle
        kova_kov2000_lifetime_flow_witness
        kova_kov2130_manager_authorization
        kova_kov2130_manager_cli
        kova_kov2131_policy_transfer
        kova_kov2131_policy_boundary
        kova_kov2132_with_trace
        kova_kov2132_with_boundary
        kova_task_local_O0
        kova_task_local_O3
        kova_kov2107_closure_capture_env
        kova_kov2043_goosedb_batch
        kova_kov2074_origins
        kova_kov2074_imported
        kova_kov2068_storage
        kova_kov2068_storage_cli
        kova_kov2069_manager_slots
        kova_kov2069_manager_slots_cli
        kova_kov2071_prefix
        kova_kov2071_zero
        kova_kov2071_batch
        kova_kov2071_batch_cli
        kova_kov2072_write_buf_cli
        kova_kov2072_page
        kova_kov2072_page_bench_cli
        kova_kov2073_once_lock
        kova_kov2073_once_lock_cli
        kova_kov2104_cursor
        kova_kov2104_ownership
        kova_kov2104_ownership_sanitize
        kova_manager_resource_flow
        kova_kov1996_drop_quiescence
        kova_kov1999_cross_pkg_projection_summary
        kova_mega2b_borrow_views_conformance
        kova_kov2004_2008_borrow_views_cursor
        kova_kov2009_2011_derived_views_suspend
        kova_kov2101_cursor_published
        kova_kov2010_conditional_borrow_views
        kova_kov2010_conditional_borrow_views_conformance
        kova_kov2140_vec_clone_bounds
        kova_kov2049_text_view_borrow
        kova_kov2002_cleanup_obligations
        kova_kov2002_hir_pir_cleanup_obligations
        kova_kov1910_semantic_diff_caller_impact
        kova_kov2030_obs_business_trace_isolation
        kova_kov2038_numeric_trap_obs_degradation
        kova_kov1907_concurrent_retry_shrink
        kova_rt_select_budget
        kova_rt_core_mem_tests
        kova_rt_arena_dma_reclaim_tests
        kova_rt_mem_arena_obs_tests
        kova_rt_mem_arena_obs_conformance_tests
        kova_rt_mem_wasm_minimal_obs_tests
        kova_rt_debug_tests
        kova_pal_windows_env_tests
        kova_rt_collections_tests
        kova_rt_lightlock_tests
        kova_obs_log_export_tests
        kova_obs_task_envelope_tests
        kova_rt_os_crypto_tests
        kova_rt_os_crypto_prod_tests
        kova_rt_obs_stub_tests
        kova_obs_causal_identity_test
        kova_obs_control_plane_test
        kova_obs_event_ring_test
        kova_obs_watch_capture_test
        kova_obs_why_diff_evidence_test
        kova_obs_why_diff_cli_tests
        kova_obs_cost_comparison_harness
        kova_obs_export_lifecycle_and_redaction
        kova_m23_task_arena_tests
        kova_cross_manager_transfer_cancel
        kova_kov2041_numeric
        kova_verify_z3_tests
        kova_verify_v2_tests
        kova_verify_honesty_tests
        kova_ratchet_e1905_tests
        kova_kov1691_e5_neg
        kova_kov1691_consumer_matrix
        kova_verify_trust_replay_tests
        kova_verify_ghost_erasure_kov1871
        kova_kov1903_evidence
        kova_kov1906_verify_obs_conflict
        kova_kov1978_nested_invariant_coverage
        kova_kov1900_budget
        kova_kov1902_cleanup_progress
        kova_kov1917_combined_stress
        kova_kov2021_combined_budget
        kova_rfc0052_progress_and_budgets_cli
        kova_kov1899_retry
        kova_kov1897_outcomes
        kova_sql_custom_annotations_noninterference
        kova_kov1897_channel
        kova_kov1966_channel
        kova_kov1699_string_snapshot_conformance
        kova_kov1699_string_snapshot_vs_borrowed_view
        kova_kov2046_length_aware_text
        kova_kov2046_length_aware_text_conformance
        kova_kov2049_text_views
        kova_kov2050_unicode_iteration
        kova_std_unicode16_conformance
        kova_contract_ir_wdvc_kov1690
        kova_prod_profile_to_sim_kov1890
        kova_manager_lifecycle_witness
        kova_shared_evidence_interop_tests
        kova_dual_manager_witness
        wave053_pgo_s3
        kova_kpgo_train
        kova_kpgo_use
        kova_bmc_model_v1
        kova_kov1923_small_domain_enum
        kova_kov1924_bmc
        kova_kov1927_bmc
        kova_kov1928_bmc
        kova_kov1929_bmc
        kova_kov1930_bmc
        kova_kov1931_bmc
        kova_kov1932_bmc
        kova_kov1933_bmc
        kova_kov1934_bmc
        kova_kov1935_bmc
        kova_kov1936_bmc
        kova_kov2122_third_party_rule_lock
        kova_emit_analysis_closures_and_filter
        kova_fact_wire_find_item
        kova_verify_g1_enum_termination_ghost
        kova_pack2_default_uninit
        kova_pack2_numeric_signoff
        kova_pack2_openness_patterns
        kova_pack2_text_signoff
        kova_pack2_traits_collections
        cli_final_wave_a_ownership
        cli_final_wave_a_verify_loop
        cli_final_wave_a_domain_modeling
        cli_final_wave_a_obligations_cache
        cli_final_wave_a_signoff_parity
    )
    if(NOT WIN32)
        list(APPEND _kova_zerokir_active_ctests kova_rt_async_dns_tests)
    endif()
    get_property(_kova_all_ctests DIRECTORY PROPERTY TESTS)
    foreach(_kova_t IN LISTS _kova_all_ctests)
        list(FIND _kova_zerokir_active_ctests "${_kova_t}" _kova_idx)
        if(_kova_idx EQUAL -1)
            set_tests_properties("${_kova_t}" PROPERTIES DISABLED TRUE)
        endif()
    endforeach()
endif()

# Long-running suites commonly spawn compilers. Reserve at least two CTest
# slots unless a suite already has a stronger reservation or runs serially.
get_property(_keel_registered_tests DIRECTORY PROPERTY TESTS)
foreach(_keel_test IN LISTS _keel_registered_tests)
    get_property(_keel_timeout TEST "${_keel_test}" PROPERTY TIMEOUT)
    get_property(_keel_processors TEST "${_keel_test}" PROPERTY PROCESSORS)
    get_property(_keel_serial TEST "${_keel_test}" PROPERTY RUN_SERIAL)
    if(_keel_timeout AND _keel_timeout GREATER_EQUAL 300 AND NOT _keel_processors AND NOT _keel_serial)
        set_property(TEST "${_keel_test}" PROPERTY PROCESSORS 2)
    endif()
endforeach()

add_test(NAME kova_kov1953_object_storage
    COMMAND "${Python3_EXECUTABLE}" -B "${CMAKE_CURRENT_SOURCE_DIR}/tests/object_storage/test_events.py")
add_test(NAME kova_kov1956_shared_handle_page_guard
    COMMAND "${Python3_EXECUTABLE}" -B
        "${CMAKE_CURRENT_SOURCE_DIR}/tests/object_storage/test_kov1956_shared_handle_page_guard.py")
set_tests_properties(kova_kov1956_shared_handle_page_guard PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    ENVIRONMENT "KOVA_BIN=${_keel_public_exe};KOVA_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KOVA_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std"
    TIMEOUT 300)
add_test(NAME kova_kov1958_retained_storage
    COMMAND "${Python3_EXECUTABLE}" -B
        "${CMAKE_CURRENT_SOURCE_DIR}/tests/object_storage/test_kov1958_retained_storage.py")
set_tests_properties(kova_kov1958_retained_storage PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    ENVIRONMENT "KOVA_BIN=${_keel_public_exe};KOVA_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KEEL_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KOVA_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std;KEEL_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std"
    PROCESSORS 2 TIMEOUT 300)
add_test(NAME pir_drop_storage_contract
    COMMAND "${Python3_EXECUTABLE}" -B "${CMAKE_CURRENT_SOURCE_DIR}/tests/object_storage/test_pir_storage.py"
            "${_keel_public_exe}")
set_tests_properties(pir_drop_storage_contract PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    ENVIRONMENT "KOVA_BIN=${_keel_public_exe};KOVA_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KEEL_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KOVA_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std;KEEL_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std;KEEL_CGU_JOBS=1;KOVA_QUERY_JOBS=1"
    TIMEOUT 300)

add_test(NAME kova_kov1954_file_completion
    COMMAND "${Python3_EXECUTABLE}" -B "${CMAKE_CURRENT_SOURCE_DIR}/tests/fs/kov1954_faults.py"
            "${_keel_public_alias}")
set_tests_properties(kova_kov1954_file_completion PROPERTIES TIMEOUT 240)

add_test(NAME kova_kov1955_scope_arena
    COMMAND "${_keel_public_alias}" test tests/std_units/core/kov1955_scope_arena_test.kova)
set_tests_properties(kova_kov1955_scope_arena PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}" TIMEOUT 240)

add_test(NAME kova_kov1964_task_scope COMMAND "${_keel_public_alias}" test tests/conformance/kov1964_task_scope.kova)
set_tests_properties(kova_kov1964_task_scope PROPERTIES WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}" TIMEOUT 240)

add_test(NAME kov1912_order_refund
    COMMAND "${Python3_EXECUTABLE}" -B "${CMAKE_CURRENT_SOURCE_DIR}/examples/order_refund/verify.py"
        "${_keel_public_exe}")
set_tests_properties(kov1912_order_refund PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}" TIMEOUT 240)

add_test(NAME kov1961_std_api_manifest
    COMMAND "${Python3_EXECUTABLE}" -B "${CMAKE_CURRENT_SOURCE_DIR}/tests/tooling/test_std_api_manifest.py")
set_tests_properties(kov1961_std_api_manifest PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}" TIMEOUT 30)

add_test(NAME kov1905_trust_manifest
    COMMAND "${Python3_EXECUTABLE}" -B "${CMAKE_CURRENT_SOURCE_DIR}/tests/tooling/test_trust_manifest.py")
set_tests_properties(kov1905_trust_manifest PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    ENVIRONMENT "KOVA_BIN=${_keel_public_exe}" TIMEOUT 240)

add_test(NAME kova_kov1894_eval_order_trace
    COMMAND "${Python3_EXECUTABLE}" -B
        "${CMAKE_CURRENT_SOURCE_DIR}/tests/cli/eval-order-trace/test_trace.py"
        "${_keel_public_alias}")
set_tests_properties(kova_kov1894_eval_order_trace PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}" TIMEOUT 240)

add_test(NAME kova_kov1991_resource_facts_identity
    COMMAND "${Python3_EXECUTABLE}" -B "${CMAKE_CURRENT_SOURCE_DIR}/tests/cli/resource-facts-identity/test_identity.py" "${_keel_public_alias}")
set_tests_properties(kova_kov1991_resource_facts_identity PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}" TIMEOUT 240)

add_test(NAME kova_kov1995_resource_source_graph
    COMMAND "${Python3_EXECUTABLE}" -B "${CMAKE_CURRENT_SOURCE_DIR}/tests/cli/resource-facts-identity/test_source_graph.py" "${_keel_public_alias}")
set_tests_properties(kova_kov1995_resource_source_graph PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}" TIMEOUT 150)
add_test(NAME kova_kov1976_checked_constructors_immutable
    COMMAND "${Python3_EXECUTABLE}" -B -m unittest discover -s tests/cli/checked-constructors-immutable)
set_tests_properties(kova_kov1976_checked_constructors_immutable PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}" TIMEOUT 240
    ENVIRONMENT "KOVA_BIN=${_keel_public_exe};KOVA_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std")

add_test(NAME kova_bg_task_ownership
    COMMAND "${Python3_EXECUTABLE}" -B -m unittest discover -s tests/cli/bg-task-ownership)
set_tests_properties(kova_bg_task_ownership PROPERTIES
    WORKING_DIRECTORY "${CMAKE_CURRENT_SOURCE_DIR}"
    ENVIRONMENT "KOVA_BIN=${_keel_public_exe};KOVA_SOURCE_ROOT=${CMAKE_CURRENT_SOURCE_DIR};KOVA_STD_DIR=${CMAKE_CURRENT_SOURCE_DIR}/std"
    TIMEOUT 180)
