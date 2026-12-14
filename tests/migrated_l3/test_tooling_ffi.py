"""Port tests/test_tooling_ffi.cpp to the public compiler and generated C ABI.

Run with python3 test_tooling_ffi.py /path/to/kova [--bootstrap /path/to/kova-bootstrap].
A sibling kova-bootstrap is used by default when available.
"""

import argparse
import ctypes
import json
import os
import subprocess
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory


FIXTURES = Path(__file__).resolve().parents[1] / "fixtures"


class CPoint(ctypes.Structure):
    # Matches the two int64_t fields in the generated C header.
    _fields_ = [("x", ctypes.c_int64), ("y", ctypes.c_int64)]


def shared_library_name(stem):
    if os.name == "nt":
        return stem + ".dll"
    if sys.platform == "darwin":
        return "lib" + stem + ".dylib"
    return "lib" + stem + ".so"


def lsp_frame(method, *, request_id=None, params=None):
    message = {"jsonrpc": "2.0", "method": method}
    if request_id is not None:
        message["id"] = request_id
    if params is not None:
        message["params"] = params
    body = json.dumps(message).encode("utf-8")
    return f"Content-Length: {len(body)}\r\n\r\n".encode("ascii") + body


def lsp_responses(output):
    while output:
        header, separator, payload = output.partition(b"\r\n\r\n")
        if not separator or not header.startswith(b"Content-Length: "):
            raise ValueError(f"invalid LSP header: {header!r}")
        length = int(header.removeprefix(b"Content-Length: "))
        if not 0 < length <= len(payload):
            raise ValueError(f"invalid LSP payload length: {length}")
        yield json.loads(payload[:length])
        output = payload[length:]


class ToolingFFI(unittest.TestCase):
    bootstrap = None

    def setUp(self):
        temporary = TemporaryDirectory(prefix="keel-tooling-ffi-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()

    def write(self, name, content):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8", newline="\n")
        return path

    def invoke(self, *args, status=0, cwd=None, input=None, compiler=None, env=None):
        result = subprocess.run(
            [compiler or self.compiler, *args], input=input, capture_output=True,
            encoding=None if isinstance(input, bytes) else "utf-8",
            cwd=cwd or self.root, env=env, timeout=60,
        )
        details = (result.args, result.stdout, result.stderr)
        if status is None:
            self.assertGreater(result.returncode, 0, details)
        else:
            self.assertEqual(result.returncode, status, details)
        return result

    def check(self, *args, **kwargs):
        return self.invoke(*args, **kwargs).stdout

    def require_bootstrap(self):
        if self.bootstrap is None:
            self.skipTest("kova-bootstrap is unavailable; pass --bootstrap to supply it")
        return self.bootstrap

    def test_public_cli_tools(self):
        self.assertRegex(
            self.check("--version"),
            r"^kova \d+\.\d+\.\d+(?:-[0-9A-Za-z.-]+)?(?:\+[0-9A-Za-z.-]+)? \(stage1 self-hosted\)$",
        )
        project = self.root / "cli_project"
        self.write("cli_project/mod.kova", """Mod {
    name: "cli_project",
    version: "0.2.0",
    keel: "0.2.0",
    paths: ["src", "mod.kova"],
    capabilities: [],
}
""")
        self.write("cli_project/src/main.kova", """//! Probe package.
//!
//! ```keel
//! assert_eq(2 + 1, 3)
//! ```
package cli_project

/// Adds one.
pub fn add_one(value: i64) -> i64 { value + 1 }

fn main() -> i64 {
    let unused = 1
    let mut stable = 2
    stable
}
""")
        self.check("tidy", "--check", project)
        self.check("tidy", project)
        unformatted = "@pure pub fn twice(value:i64)->i64{value*2}\n"
        source = self.write("cli_project/src/fmt_v02.kova", unformatted)
        self.check("fmt", "--check", source, status=1)
        self.assertEqual(self.check("fmt", "--stdin", input=unformatted),
                         "@pure\npub fn twice(value: i64) -> i64 { value * 2 }\n")
        self.check("fmt", "--check", "--stdin", input=unformatted, status=1)
        self.check("fmt", source)
        self.check("fmt", "--check", source)

        site = self.root / "site"
        self.check("doc", "--html", "-o", site, project)
        for name in ("index.html", "main.html"):
            self.assertTrue((site / name).is_file(), name)
        doctest = self.check("test", "--doc", project)
        self.assertIn("running 1 doc-tests", doctest)
        self.assertIn("1 passed; 0 failed; 0 ignored", doctest)

        lint = self.check("lint", "--format=json", project)
        for rule in ("unused_variables", "unused_mut"):
            self.assertIn(f'"rule":"{rule}"', lint)
        self.check("lint", "--fix", "--format=json", project)
        self.assertEqual(json.loads(self.check("lint", "--format=json", project))["warning_count"], 0)

        cache = self.root / "global_cache"
        info = json.loads(self.check("cache", "info", "--format=json", "--global-cache-dir", cache))
        self.assertEqual(info["cache_source"], "explicit")
        self.assertEqual(Path(info["global_cache"]), cache)
        for field in ("total_bytes", "cas_count"):
            self.assertIs(type(info[field]), int)
            self.assertGreaterEqual(info[field], 0)
        self.assertIn("corrupted 0", self.check("cache", "verify", "--global-cache-dir", cache))
        self.assertIn("2 passed, 0 failed", self.check("check", "--all-targets", project))
        self.assertIn("passed, 0 failed", self.check("check", "./...", cwd=project))

    def test_semantic_snapshot_and_artifacts(self):
        source = self.write("analysis.kova", """package analysis
/// A documented C export.
@export("double_value")
pub fn twice(value: i64) -> i64 { return value * 2 }
@repr(.c)
pub struct Packet { lanes: [2][3]u64; data: *mut void }
@export
fn read_packet(packet: *const Packet) -> *const Packet { return packet }
pub enum Sample { Box { words: i64 } }
pub trait Contract { type Item }
""")
        snapshot = self.check("check", source, "--emit-sema-json")
        self.assertEqual(self.check("check", source, "--emit-sema-json"), snapshot)
        semantic = json.loads(snapshot)
        self.assertEqual(semantic["schema_version"], 1)
        self.assertEqual(semantic["files"][0]["package"], "analysis")
        self.assertEqual(semantic["diagnostics"], [])
        symbols = {item["qualified_name"]: item for item in semantic["symbols"]}
        for name, expected in (
            ("analysis.twice", {"kind": "fn", "signature": "fn twice(value: i64) -> i64",
                                "doc": "A documented C export.", "line": 4, "length": 5,
                                "is_pub": True}),
            ("analysis.twice.value", {"kind": "param", "type": "i64"}),
            ("analysis.Sample.Box.words", {"kind": "field", "type": "i64"}),
            ("analysis.Contract.Item", {"kind": "type"}),
        ):
            self.assertEqual({key: symbols[name][key] for key in expected}, expected, name)
        warnings = self.write("warning.kova", """@deprecated(since: "0.1")
fn legacy() -> i64 { 1 }
fn use_legacy() -> i64 { legacy() }
""")
        warned = self.invoke("check", warnings, "--emit-sema-json")
        self.assertEqual(warned.stderr, "")
        self.assertEqual(json.loads(warned.stdout)["diagnostics"][0]["severity"], "warning")

        header = self.root / "public.h"
        self.check("build", source, "--emit-c-header", header)
        declarations = header.read_text(encoding="utf-8")
        for declaration in ("int64_t double_value(int64_t value);", "uint64_t lanes[2][3];",
                            "void *data;", "const Packet *read_packet(const Packet *packet);"):
            self.assertIn(declaration, declarations)
        bindings = self.root / "bindings.kova"
        self.check("bindgen", header, "-o", bindings)
        self.check("check", bindings)
        self.assertIn("@double_value", self.check("check", source, "--emit-llvm", "-O3"))
        json.loads(self.check("check", source, "--emit-mgr-graph=json"))

        string_index = self.write("string_index.kova", """extern "C" fn keel_str_byte_len(text: String) -> i64
fn sum_bytes(text: String) -> i64 {
    let length = unsafe { keel_str_byte_len(text) }
    let mut sum = 0
    for i in 0..length { sum += text[i] as i64 }
    return sum
}
fn main() -> i64 { return sum_bytes("abc") }
""")
        ir = self.check("check", string_index, "--emit-llvm", "-O0")
        self.assertNotIn("@keel_str_byte_at", ir)
        self.assertIn("call i64 @keel.foreign.abi.keel_str_byte_len(", ir)
        self.assertNotIn("call i64 @keel_str_byte_len(", ir)
        for fragment in ("@keel_str_byte_len", "memory(argmem: read)", "nounwind", "willreturn"):
            self.assertIn(fragment, ir)

    @unittest.skipUnless(os.name == "nt", "requires a native COFF link")
    def test_coff_o0_inspection_retains_unused_functions(self):
        source = self.write("coff_dead.kova", """extern "C" fn optional_library_function() -> i64
fn unused() -> i64 { return unsafe { optional_library_function() } }
fn main() -> i64 { return 0 }
""")
        ir = self.check("check", source, "--emit-llvm", "-O0")
        self.assertIn("@keel_fn_unused()", ir)
        self.assertIn("call i64 @optional_library_function()", ir)
        output = self.root / "coff_dead.exe"
        self.check("build", source, "-O0", "-o", output)
        self.assertEqual(subprocess.run([output], timeout=30).returncode, 0)

    def exports(self, library):
        if os.name == "nt":
            command = ["dumpbin", "/exports", library]
        elif sys.platform == "darwin":
            command = ["nm", "-gU", library]
        else:
            command = ["nm", "-D", "--defined-only", library]
        result = subprocess.run(command, capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)
        names = {line.split()[-1] for line in result.stdout.splitlines() if line.split()}
        if sys.platform == "darwin":
            names = {name.removeprefix("_") for name in names}
        return names

    def test_shared_c_abi(self):
        source = FIXTURES / "c_abi_shared_lib.kova"
        library = self.root / shared_library_name("keel_demo")
        header = self.root / "keel_demo.h"
        self.check("build", "--shared", "--verify-llvm", source, "-o", library,
                   f"--emit-c-header={header}")
        self.assertTrue(library.is_file())
        declarations = header.read_text(encoding="utf-8")
        self.assertRegex(declarations, r"struct CPoint\s*\{\s*int64_t x;\s*int64_t y;\s*\};")
        for declaration in (
            "int64_t keel_mul(int64_t a, int64_t b);",
            "CPoint keel_point_add(CPoint a, CPoint b);",
            "int64_t keel_fib_runtime(int64_t n);",
            "void keel_scale_ptr(CPoint *p, int64_t factor);",
        ):
            self.assertIn(declaration, declarations)
        default_output = self.root / "shared_default"
        default_output.mkdir()
        self.check("build", "--shared", source, cwd=default_output)
        self.assertTrue((default_output / shared_library_name(source.stem)).is_file())

        exports = self.exports(library)
        self.assertLessEqual({"keel_mul", "keel_point_add", "keel_fib_runtime", "keel_scale_ptr"}, exports)
        self.assertNotIn("main", exports)
        for name in exports:
            self.assertFalse(name.startswith(("keel_fn_", "keel_arena_", "keel_chunk_")), name)

        with_main = self.write("shared_with_main.kova", """@export
fn shared_value(value: i64) -> i64 { value + 1 }
fn main() -> i64 { return 7 }
""")
        main_library = self.root / shared_library_name("shared_with_main")
        self.check("build", "--shared", with_main, "-o", main_library)
        if os.name != "nt":  # The original probes this export table on macOS and Linux.
            exports = self.exports(main_library)
            self.assertIn("shared_value", exports)
            self.assertNotIn("main", exports)

        native = ctypes.CDLL(str(library))
        # Register after the temporary directory so that DLLs are closed before deletion.
        if os.name == "nt":
            from _ctypes import FreeLibrary
            self.addCleanup(FreeLibrary, native._handle)
        else:
            from _ctypes import dlclose
            self.addCleanup(dlclose, native._handle)
        native.keel_mul.argtypes = [ctypes.c_int64, ctypes.c_int64]
        native.keel_mul.restype = ctypes.c_int64
        native.keel_point_add.argtypes = [CPoint, CPoint]
        native.keel_point_add.restype = CPoint
        native.keel_fib_runtime.argtypes = [ctypes.c_int64]
        native.keel_fib_runtime.restype = ctypes.c_int64
        native.keel_scale_ptr.argtypes = [ctypes.POINTER(CPoint), ctypes.c_int64]
        native.keel_scale_ptr.restype = None

        self.assertEqual(native.keel_mul(6, 7), 42)
        left, right = CPoint(1, 2), CPoint(3, 4)
        point = native.keel_point_add(left, right)
        self.assertEqual((point.x, point.y), (4, 6))
        self.assertEqual((left.x, left.y, right.x, right.y), (1, 2, 3, 4))
        self.assertEqual(native.keel_fib_runtime(10), 89)

        # The middle record is a writable view into caller-owned storage.
        buffer = (CPoint * 3)(CPoint(11, -13), CPoint(5, -3), CPoint(17, -19))
        scaled = buffer[1]
        native.keel_scale_ptr(ctypes.byref(scaled), 4)
        self.assertEqual([(p.x, p.y) for p in buffer], [(11, -13), (20, -12), (17, -19)])
        scaled.x = 7
        native.keel_scale_ptr(ctypes.byref(scaled), -1)
        self.assertEqual([(p.x, p.y) for p in buffer], [(11, -13), (-7, 12), (17, -19)])

        if os.name != "nt":
            self.check_c_host(library)

    def check_c_host(self, library):
        # Compile a second consumer against the actual generated declaration.
        source = self.write("shared_host.c", """
#include "keel_demo.h"
#include <dlfcn.h>

int main(int argc, char **argv) {
    if (argc != 2) return 10;
    void *library = dlopen(argv[1], RTLD_NOW | RTLD_LOCAL);
    if (!library) return 11;
    int64_t (*multiply)(int64_t, int64_t) = dlsym(library, "keel_mul");
    CPoint (*add)(CPoint, CPoint) = dlsym(library, "keel_point_add");
    int64_t (*fibonacci)(int64_t) = dlsym(library, "keel_fib_runtime");
    void (*scale)(CPoint *, int64_t) = dlsym(library, "keel_scale_ptr");
    if (!multiply || !add || !fibonacci || !scale) return 12;
    if (multiply(6, 7) != 42) return 13;
    CPoint sum = add((CPoint){1, 2}, (CPoint){3, 4});
    if (sum.x != 4 || sum.y != 6) return 14;
    if (fibonacci(10) != 89) return 15;
    CPoint scaled = {5, -3};
    scale(&scaled, 4);
    if (scaled.x != 20 || scaled.y != -12) return 16;
    return dlclose(library) == 0 ? 0 : 17;
}
""")
        executable = self.root / "shared_host"
        command = ["cc", "-std=c11", source, "-o", executable]
        if sys.platform != "darwin":
            command.append("-ldl")
        result = subprocess.run(command, capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)
        result = subprocess.run([executable, library], capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, 0, (result.stdout, result.stderr))

    def test_export_diagnostics(self):
        for name, program, code in (
            ("retired_named_export_alias", '@export(name: "a", symbol: "b")\nfn f() -> i64 { 1 }\n', "E0920"),
            ("duplicate_export", '@export("dup")\nfn f() -> i64 { 1 }\n@export("dup")\nfn g() -> i64 { 2 }\n',
             "E0818"),
            ("invalid_export_signature", '@export("keel_alias")\nfn f(value: Option[i64]) -> i64 { 1 }\n',
             "E0817"),
        ):
            with self.subTest(name=name):
                source = self.write(name + ".kova", program)
                self.assertIn(code, self.invoke("check", source, status=1).stderr)

    def test_native_libc_pointers(self):
        # Keep the allocation live through -O3 so the native run must link both libc calls.
        source = self.write("native-libc.kova", """extern "C" fn strchr(s: String, byte: i32) -> *const u8
extern "C" fn malloc(size: usize) -> *mut i64
extern "C" fn free(ptr: *mut void)
@export("allocate_word")
fn allocate_word() -> *mut i64 { return unsafe { malloc(8) } }
@export("release_word")
fn release_word(memory: *mut void) { unsafe { free(memory) } }
fn increment(memory: *mut i64) -> i64 {
    unsafe {
        *memory += 2
        return *memory
    }
}
fn main() -> i64 {
    unsafe {
        let byte = strchr("foo", 102)
        let memory = allocate_word()
        *memory = 40
        let value = increment(memory)
        release_word(memory as *mut void)
        let missing = Some(strchr("foo", 122))
        let tagged = match missing { .Some(_) => true, .None => false }
        let expected: u8 = 102
        if *byte == expected && value == 42 && tagged { 0 } else { 1 }
    }
}
""")
        for optimization in ("-O0", "-O3"):
            with self.subTest(optimization=optimization):
                ir = self.check("check", source, "--emit-llvm", optimization)
                for symbol in ("malloc", "free"):
                    self.assertRegex(ir, rf"\bcall\b[^\n]*@{symbol}\(")
                self.check("run", source, optimization)

    def compile_c_fixture(self, fixture):
        if os.name == "nt":
            object_file = fixture.with_suffix(".obj")
            # Let Keel's linker select the CRT.
            command = ["cl", "/nologo", "/std:c11", "/Zl", "/c", fixture, f"/Fo{object_file}"]
        else:
            object_file = fixture.with_suffix(".o")
            command = ["cc", "-std=c11", "-c", fixture, "-o", object_file]
        result = subprocess.run(command, cwd=self.root, capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, 0, (result.stdout, result.stderr))
        return object_file

    def test_fieldless_enum_abi(self):
        fixture = self.write("enum.c", """#include <stdint.h>
enum Mode { Read, Write };
enum Mode choose_mode(enum Mode mode) { return mode == Write ? Read : Write; }
uint8_t choose_byte(uint8_t tag) { return tag == 1 ? 0 : 1; }
""")
        object_file = self.compile_c_fixture(fixture)
        source = self.write("enum.kova", """
@repr(.c)
enum Mode { Read, Write }
@repr(.u8)
enum ByteTag { First, Second }
extern "C" fn choose_mode(mode: Mode) -> Mode
extern "C" fn choose_byte(tag: ByteTag) -> ByteTag
fn main() -> i64 {
    unsafe {
        assert(choose_mode(Mode.Write) == Mode.Read)
        assert(choose_mode(Mode.Read) == Mode.Write)
        assert(choose_byte(ByteTag.Second) == ByteTag.First)
        assert(choose_byte(ByteTag.First) == ByteTag.Second)
    }
    return 0
}
""")
        for optimization in ("-O0", "-O3"):
            with self.subTest(optimization=optimization):
                self.check("run", source, optimization, f"--link-lib={object_file}")

    def test_native_pointer_ownership(self):
        fixture = self.write("native-pointer.c", """#include <stdbool.h>
#include <stdint.h>
#include <stdlib.h>

static int64_t *allocation;
static size_t releases;
static bool released_allocation;

int64_t *ffi_allocate(size_t size) {
    allocation = malloc(size);
    if (allocation == NULL) abort();
    return allocation;
}

void ffi_release(void *ptr) {
    ++releases;
    if (allocation != NULL && ptr == allocation) {
        released_allocation = true;
        free(allocation);
        allocation = NULL;
    }
}

bool ffi_release_verified(void) {
    return releases == 1 && released_allocation;
}
""")
        object_file = self.compile_c_fixture(fixture)
        source = self.write("native-pointer.kova", """extern "C" fn strchr(s: String, byte: i32) -> *const u8
extern "C" fn ffi_allocate(size: usize) -> *mut i64
extern "C" fn ffi_release(ptr: *mut void)
extern "C" fn ffi_release_verified() -> bool
fn main() -> i64 {
    unsafe {
        let byte = strchr("foo", 102)
        let memory = ffi_allocate(8)
        *memory = 40
        *memory += 2
        let value = *memory
        ffi_release(memory as *mut void)
        let missing = Some(strchr("foo", 122))
        let tagged = match missing { .Some(_) => true, .None => false }
        let expected: u8 = 102
        if !ffi_release_verified() { return 2 }
        if *byte == expected && value == 42 && tagged { 0 } else { 1 }
    }
}
""")
        for optimization in ("-O0", "-O3"):
            with self.subTest(optimization=optimization):
                self.check("run", source, optimization, f"--link-lib={object_file}")

    def test_extern_c_safety_and_metadata(self):
        unsafe_calls = self.write("unsafe-calls.kova", """extern "C" fn external()
extern "C" fn invalid(slice: []u8)
fn direct() { external() }
fn indirect() { let call = external; call() }
fn load(p: *const i64) -> i64 { *p }
fn write(p: *const i64) { unsafe { *p = 1 } }
""")
        diagnostics = self.check("check", unsafe_calls, "--format=json", status=1)
        for fragment in ("E0223", "E0224", "E0226", "E0203", "function value requires"):
            self.assertIn(fragment, diagnostics)

        module = self.write("native_module.kova", """package native_module
pub extern "C" fn imported_native(p: *mut void)
""")
        metadata = self.check("check", module, "--emit-bmeta")
        self.assertIn('"extern_abi":"c"', metadata)
        module.unlink()
        self.write("native_module.bmeta", metadata)
        consumer = self.write("native_consumer.kova", """import native_module
fn call(p: *mut void) { imported_native(p) }
""")
        self.assertIn("E0224", self.check("check", consumer, "--format=json", status=1))
        bundled = self.write("bootstrap-ffi.kova", "import x.cache\nimport std.math\nfn main() {}\n")
        self.check("check", bundled)

    def test_syntax_only(self):
        unresolved = self.write("unresolved.kova", "fn main() -> Unknown { return missing().field + 1 }\n")
        self.assertIn("(fn main", self.check("check", unresolved, "--syntax-only", "--dump-ast"))
        self.check("check", unresolved, status=1)
        malformed = self.write("malformed.kova", "fn main() -> Unknown { return missing().field + }\n")
        output = self.check("check", malformed, "--syntax-only", "--format=json", status=1)
        diagnostic = json.loads(output)["targets"][0]["diagnostics"][0]
        self.assertEqual(diagnostic["code"], "E0101")
        self.assertGreater(diagnostic["offset"], 30)

    def test_public_project_and_arguments(self):
        project = self.root / "public project"
        support = self.root / "support"
        self.check("init", project)
        self.check("init", support, "--lib")
        self.write("support/src/lib.kova", "package support\npub fn answer() -> i64 { return 42 }\n")
        self.write("public project/mod.kova", 'Mod {name: "public_project", deps: .{support: .{path: "../support"}}}')
        self.write("public project/src/main.kova", """package public_project
import support
extern "C" fn keel_argv(index: i64) -> String
fn main() -> i64 {
    assert_eq(answer(), 42)
    println(unsafe { keel_argv(1) })
    return 0
}
""")
        self.check("fetch", project)
        self.assertTrue((project / "kova.lock").is_file())
        self.check("fetch", project, "--offline")
        self.check("check", project)
        self.check("build", project, "--release")
        binary = "public_project.exe" if os.name == "nt" else "public_project"
        self.assertTrue((project / "kova-out/bin" / binary).is_file())
        argument = "literal space & apostrophe '"
        self.assertEqual(self.check("run", project, "-O0", "--", argument), argument + "\n")
        self.assertIn("[PASS] arithmetic", self.check("test", project, "-O3"))

    def test_public_lsp(self):
        session = (
            lsp_frame("initialize", request_id=1, params={})
            + lsp_frame("shutdown", request_id=2)
            + lsp_frame("exit")
        )
        output = self.check("lsp", input=session)
        initialized, shut_down = lsp_responses(output)
        self.assertEqual(initialized["result"]["serverInfo"], {"name": "kova", "version": "0.5.0"})
        self.assertIs(initialized["result"]["capabilities"]["hoverProvider"], True)
        self.assertEqual(shut_down, {"jsonrpc": "2.0", "id": 2, "result": None})

    # These cases were under KEEL_TEST_LEGACY_STAGE0. Exercise the externally
    # observable contracts via the public compiler wherever it exposes them.
    def test_project_preflight_and_discovery(self):
        project = self.root / "my-project"
        self.check("init", project)
        main_file = project / "src/main.kova"
        main = main_file.read_bytes()
        self.assertIn(b"package my_project", main)
        self.invoke("init", project, status=None)
        self.assertEqual(main_file.read_bytes(), main)
        occupied = self.write("occupied/tests/main_test.kova", "existing")
        self.invoke("init", self.root / "occupied", status=None)
        self.assertFalse((self.root / "occupied/mod.kova").exists())
        self.assertEqual(occupied.read_bytes(), b"existing")

        self.check("build", project)
        binary = "my_project.exe" if os.name == "nt" else "my_project"
        self.assertTrue((project / "kova-out/bin" / binary).is_file())
        self.write("my-project/src/helper.kova", "package helper\npub fn answer() -> i64 { 42 }\n")
        self.write("my-project/tests/extra_test.kova", 'import helper\n@test("extra")\nfn extra() -> void { assert_eq(answer(), 42) }\n')
        kept_object = self.write("my-project/.kova_stage0.o", "keep object")
        kept_binary = self.write("my-project/.kova_run_bin", "keep binary")
        self.check("test", project)
        self.check("run", cwd=project / "src")
        self.check("test", cwd=project / "src")
        self.assertEqual(kept_object.read_bytes(), b"keep object")
        self.assertEqual(kept_binary.read_bytes(), b"keep binary")
        self.write("my-project/tests/extra_test.kova", '@test("extra")\nfn extra() -> void { missing() }\n')
        self.assertIn("extra_test.kova", self.invoke("test", cwd=project / "src", status=None).stderr)

    def test_lsp_syntax_error_and_recovery(self):
        document = {"uri": (self.root / "broken.kova").as_uri()}
        session = (
            lsp_frame("initialize", request_id=1, params={})
            + lsp_frame("initialized", params={})
            + lsp_frame("textDocument/didOpen", params={"textDocument": {
                **document, "version": 1, "languageId": "kova", "text": "fn main( {"}})
            + lsp_frame("textDocument/didChange", params={
                "textDocument": {**document, "version": 2},
                "contentChanges": [{"text": "fn main() {}"}]})
            + lsp_frame("shutdown", request_id=2) + lsp_frame("exit")
        )
        _, opened, changed, _ = lsp_responses(self.invoke("lsp", input=session).stdout)
        diagnostic, = opened["params"]["diagnostics"]
        self.assertEqual(diagnostic["code"], "E0101")
        self.assertEqual(diagnostic["severity"], 1)
        self.assertIn("parameter", diagnostic["message"])
        self.assertEqual(diagnostic["range"]["start"], {"line": 0, "character": 9})
        self.assertEqual(changed["params"]["diagnostics"], [])

    def test_lsp_hir_note(self):
        path = self.root / "field.kova"
        session = (
            lsp_frame("initialize", request_id=1, params={})
            + lsp_frame("initialized", params={})
            + lsp_frame("textDocument/didOpen", params={"textDocument": {
                "uri": path.as_uri(), "version": 1, "languageId": "kova",
                "text": "struct UserLayout { borrowed: ref i64 }\n",
            }})
            + lsp_frame("shutdown", request_id=2)
            + lsp_frame("exit")
        )
        _, opened, _ = lsp_responses(self.invoke("lsp", input=session).stdout)
        diagnostics = opened["params"]["diagnostics"]
        message = next(d["message"] for d in diagnostics if d["code"] == "E0901")
        self.assertIn("(note: UserLayout.borrowed)", message)
        self.assertNotIn("\n", message)

    def test_lsp_denied_lint_and_recovery(self):
        document = {"uri": (self.root / "denied.kova").as_uri()}
        source = "@deny(unused_variables)\npub fn main() -> i64 { let unused = 1; return 0 }\n"
        session = (
            lsp_frame("initialize", request_id=1, params={})
            + lsp_frame("initialized", params={})
            + lsp_frame("textDocument/didOpen", params={"textDocument": {
                **document, "version": 1, "languageId": "kova", "text": source,
            }})
            + lsp_frame("textDocument/didChange", params={
                "textDocument": {**document, "version": 2},
                "contentChanges": [{"text": source.replace("return 0", "return unused")}],
            })
            + lsp_frame("shutdown", request_id=2)
            + lsp_frame("exit")
        )
        _, opened, changed, _ = lsp_responses(self.check("lsp", input=session))
        self.assertEqual(opened["method"], "textDocument/publishDiagnostics")
        diagnostic, = opened["params"]["diagnostics"]
        self.assertEqual((diagnostic["code"], diagnostic["severity"]), ("E0809", 1))
        self.assertIn("unused", diagnostic["message"])
        self.assertEqual(changed["params"]["diagnostics"], [])

    def test_lsp_overlay(self):
        path = self.root / "unsaved file.kova"
        document = {"uri": path.as_uri()}
        updated = "/// Returns the answer.\nfn answer()->i64{42}\nfn main()->i64{answer()}\n"
        session = (
            lsp_frame("initialize", request_id=1, params={})
            + lsp_frame("initialized", params={})
            + lsp_frame("textDocument/didOpen", params={"textDocument": {
                **document, "version": 1, "languageId": "keel", "text": "fn main() -> i64 { missing }\n",
            }})
            + lsp_frame("textDocument/didChange", params={
                "textDocument": {**document, "version": 2},
                "contentChanges": [{"text": updated}],
            })
            + lsp_frame("textDocument/hover", request_id="hover", params={
                "textDocument": document, "position": {"line": 2, "character": 16},
            })
            + lsp_frame("textDocument/formatting", request_id=3, params={
                "textDocument": document, "options": {"tabSize": 4, "insertSpaces": True},
            })
            + lsp_frame("shutdown", request_id=4)
            + lsp_frame("exit")
        )
        result = self.invoke("lsp", input=session)
        self.assertEqual(result.stderr, b"")
        self.assertFalse(path.exists())
        init, opened, changed, hover, formatted, stopped = lsp_responses(result.stdout)
        capabilities = init["result"]["capabilities"]
        self.assertEqual(capabilities["textDocumentSync"], 1)
        self.assertIs(capabilities["hoverProvider"], True)
        self.assertIs(capabilities["documentFormattingProvider"], True)
        self.assertEqual(opened["method"], "textDocument/publishDiagnostics")
        diagnostic, = opened["params"]["diagnostics"]
        self.assertEqual(diagnostic["code"], "E0201")
        self.assertIn("missing", diagnostic["message"])
        self.assertEqual(diagnostic["range"]["start"], {"line": 0, "character": 19})
        self.assertEqual(changed["params"]["version"], 2)
        self.assertEqual(changed["params"]["diagnostics"], [])
        self.assertEqual(hover["id"], "hover")
        markup = hover["result"]["contents"]["value"]
        self.assertIn("fn answer() -> i64", markup)
        self.assertIn("Returns the answer.", markup)
        canonical = self.write("canonical.kova", updated)
        self.check("fmt", canonical)
        edit, = formatted["result"]
        self.assertEqual(edit["newText"], canonical.read_text(encoding="utf-8"))
        self.assertEqual(stopped, {"jsonrpc": "2.0", "id": 4, "result": None})

    def test_lsp_open_unchanged_bundled_stdlib(self):
        path = Path(__file__).resolve().parents[2] / "std" / "mem" / "mem.kova"
        text = path.read_bytes().decode("utf-8")
        document = {"uri": path.as_uri()}
        symbol = "__alloc_state"
        line, declaration = next(
            (line, source) for line, source in enumerate(text.splitlines())
            if source.startswith(f"pub fn {symbol}(")
        )
        session = (
            lsp_frame("initialize", request_id=1, params={})
            + lsp_frame("initialized", params={})
            + lsp_frame("textDocument/didOpen", params={"textDocument": {
                **document, "version": 1, "languageId": "keel", "text": text,
            }})
            + lsp_frame("textDocument/hover", request_id=2, params={
                "textDocument": document,
                "position": {"line": line, "character": declaration.index(symbol)},
            })
            + lsp_frame("textDocument/didChange", params={
                "textDocument": {**document, "version": 2},
                "contentChanges": [{"text": text + "\n// Unsaved change\n"}],
            })
            + lsp_frame("shutdown", request_id=3)
            + lsp_frame("exit")
        )
        _, opened, hover, changed, _ = lsp_responses(self.check("lsp", input=session))
        self.assertEqual(opened["method"], "textDocument/publishDiagnostics")
        self.assertEqual([d for d in opened["params"]["diagnostics"] if d["severity"] == 1], [])
        self.assertIn(f"fn {symbol}(", hover["result"]["contents"]["value"])
        self.assertEqual(changed["params"]["version"], 2)
        errors = {d["code"] for d in changed["params"]["diagnostics"] if d["severity"] == 1}
        self.assertIn("E0920", errors)
        self.assertLessEqual(errors, {"E0920", "E0925"})

    def test_lsp_runtime_compat_imports(self):
        document = {"uri": (self.root / "consumer.kova").as_uri()}
        public_source = """import rt.atomic.{MemoryOrder, memory_order_code}
import rt.obs.task_context as ctx
fn main() -> void {
    assert_eq(memory_order_code(.Acquire), 2)
    assert_eq(ctx.task_envelope_empty().task_id_gen, 0)
}
"""
        session = (
            lsp_frame("initialize", request_id=1, params={})
            + lsp_frame("initialized", params={})
            + lsp_frame("textDocument/didOpen", params={"textDocument": {
                **document, "version": 1, "languageId": "keel", "text": public_source,
            }})
            + lsp_frame("textDocument/didChange", params={
                "textDocument": {**document, "version": 2},
                "contentChanges": [{"text": public_source.replace("rt.atomic", "core.atomic")}],
            })
            + lsp_frame("shutdown", request_id=2)
            + lsp_frame("exit")
        )
        _, opened, changed, _ = lsp_responses(self.check("lsp", input=session))
        self.assertEqual([d for d in opened["params"]["diagnostics"] if d["severity"] == 1], [])
        self.assertEqual([d["code"] for d in changed["params"]["diagnostics"] if d["severity"] == 1],
                         ["E0925"])

    def test_optimization_options(self):
        source = self.write("optimization.kova", """fn square(n: i64) -> i64 { return n * n }
fn main() -> i64 { return square(6) + 6 }
""")
        binary = self.root / "optimization.exe"

        def build(*flags):
            if binary.exists():
                binary.unlink()
            ir = self.check("build", source, "--emit-llvm", "-o", binary, *flags)
            self.assertTrue(binary.is_file())
            return ir

        debug = build("-O0")
        self.assertIn("call i64 @keel_fn_square", debug)
        self.assertEqual(build("-O0", "--release"), debug)
        self.assertIn("ret i64 42", build("-O2"))
        release = build("-O3")
        self.assertIn("ret i64 42", release)
        self.assertEqual(build("--opt=3"), release)
        self.assertEqual(build("--release"), release)

    def test_c_layout_diagnostics(self):
        # The successful libc/metadata/bundled-import contracts from the
        # Stage-0 FFI case are also exercised by the public Stage-1 cases above.
        # Stage-1 stops before layout validation if a function body fails.
        source = self.write("ffi-errors.kova", """
trait T { fn get(self) -> i64 }
enum E { A }
@repr(.c)
struct Bad {
    tags: [2]E
    callback: fn() -> void
    object: dyn T
    owned: ref i64
}
""")
        output = self.check("check", source, "--format=json", status=1)
        diagnostics = json.loads(output)["targets"][0]["diagnostics"]
        self.assertTrue(any(d["code"] == "E0225" and d["line"] == 6 and d["col"] == 5
                            for d in diagnostics), diagnostics)
        unsafe_source = self.write("ffi-unsafe.kova", """
extern "C" fn external() -> void
extern "C" fn bad_signature(p: []u8) -> void
fn direct() { external(); }
fn indirect() { let call = external; call(); }
fn load(p: *const i64) -> i64 { *p }
fn write(p: *const i64) { unsafe { *p = 1; } }
""")
        output = self.check("check", unsafe_source, "--format=json", status=1)
        for fragment in ("E0223", "E0224", "E0226", "E0203", "function value requires"):
            self.assertIn(fragment, output)

    def test_c_header_and_bindgen_round_trip(self):
        source = self.write("abi.kova", """package abi
@repr(.c)
pub struct Outer {
    inner: Inner
    lanes: [2][3]u64
    title: *const u8
    ptr: *mut void
}
@repr(.c, align: 16)
pub struct Inner { value: f64; enabled: bool }
@repr(.c, align: 2)
pub struct Natural { value: f64 }
@export("read_item")
fn read_item_impl(value: i64, weight: f32, name: String) -> i64 { value }
@export
fn reset(ptr: *mut Outer) -> void {}
pub fn keel_only() -> void {}
""")
        header = self.root / "abi.h"
        self.check("build", "--emit-c-header", header, source)
        declarations = header.read_text(encoding="utf-8")
        for fragment in ("#pragma once", "_Alignas(16) double value", "bool enabled",
                         "uint64_t lanes[2][3]", "const uint8_t *title", "void *ptr",
                         "int64_t read_item(int64_t value, float weight, const char *name);",
                         "void reset(Outer *ptr);"):
            self.assertIn(fragment, declarations)
        self.assertNotIn("keel_only", declarations)
        self.assertNotIn("_Alignas(2)", declarations)
        self.assertLess(declarations.index("struct Inner {"), declarations.index("struct Outer {"))

        duplicate = self.root / "duplicate.h"
        self.check("emit-header", source, "-o", duplicate)
        self.assertEqual(duplicate.read_bytes(), header.read_bytes())
        bindings = self.root / "generated.kova"
        self.check("bindgen", header, "-o", bindings)
        self.check("check", bindings)
        generated = bindings.read_text(encoding="utf-8")
        self.assertEqual(self.check("bindgen", header), generated)

        external = self.write("external.h", """#include <stdint.h>
#include <stdbool.h>
/* declarations only */
typedef struct { int64_t count; uint32_t flags; bool ready; double value; } Foo;
int64_t foo(int32_t a, const char* s);
void bar(void* ptr);
float next(const Foo *foo);
""")
        external_bindings = self.check("bindgen", external)
        for fragment in ('pub extern "C" fn foo(a: i32, s: String) -> i64',
                         "fn bar(ptr: *mut void) -> void", "fn next(foo: *const Foo) -> f32"):
            self.assertIn(fragment, external_bindings)
        self.check("check", self.write("external.kova", external_bindings))

        invalid = self.write("bad.h", "union Value { int n; };\n")
        self.assertIn("bad.h:1:", self.invoke("bindgen", invalid, "-o", bindings, status=None).stderr)
        self.assertEqual(bindings.read_text(encoding="utf-8"), self.check("bindgen", header))

    def semantic_tooling_source(self, *, stage0=False):
        program = r'''//! Public API for "tooling".
//! Second paragraph.
package tooling
/// Request identifier.
pub const REQUEST: i64 = 42
/// Payload.
pub struct Item { pub count: i64; hidden: bool }
/// Task state.
pub enum Status { Ready, Running(i64) }
/// An interface.
pub trait Read {
    @no_suspend
    fn read(self) -> i64
}
/// Legacy entry point.
@pure
@no_alloc
@no_suspend
@must_use("keep the count")
@deprecated(since: "1.2", note: "Use \"new\" API", replace_with: "fresh")
pub fn legacy(value: i64) -> i64 { value }
fn private_check() -> i64 {
    let unused = 1
    let mut unchanged = 2
    let mut changed = 3
    changed = 4
    let _ignored = 9
    @allow(deprecated, reason: "compatibility") @allow(must_use, reason: "demo only") legacy(0);
    legacy(7);
    unchanged + changed
}
'''
        if stage0:
            program = program.replace(
                "    let _ignored = 9\n",
                '    @allow(unused_variables, reason: "demo only") let ignored = 9\n',
            )
        return self.write("tooling.kova", program)

    def test_semantic_docs(self):
        source = self.semantic_tooling_source()
        docs = self.check("doc", source)
        self.assertTrue(docs.startswith('# tooling\n\nPublic API for "tooling".'), docs)
        for fragment in ("## Item", "## Status", "## Read", "## legacy", "Legacy entry point.",
                         "@pure", "@no_alloc", "@no_suspend", "Deprecated since 1.2"):
            self.assertIn(fragment, docs)
        self.assertNotIn("private_check", docs)
        metadata = self.check("doc", source, "--json")
        for fragment in ('"kind":"bdoc"', '"effect_mask":7', r'"note":"Use \"new\" API"'):
            self.assertIn(fragment, metadata)
        bdoc = self.root / "tooling.bdoc"
        self.check("doc", source, "--json", "-o", bdoc)
        self.assertEqual(bdoc.read_text(encoding="utf-8"), metadata)

    def test_lint_warnings_and_policy(self):
        lint = self.check("lint", self.semantic_tooling_source(), "--format=json")
        warnings = json.loads(lint)["warnings"]
        for rule in ("unused_variables", "unused_mut", "must_use"):
            self.assertEqual(sum(w["rule"] == rule for w in warnings), 1, lint)
        self.assertEqual({w["rule"] for w in warnings if "deprecated function" in w["message"]},
                         {"deprecated"})
        strict = self.write("strict.kova", """@deny(deprecated)
@deny(must_use)
package strict
@deprecated(since: "0.1")
fn old() {}
@must_use("keep the result")
fn required() -> i64 { 1 }
fn reject() {
    old();
    required();
    @allow(deprecated, reason: "attempted override") return
}
fn blank_reason() {
    @allow(must_use) return
}
""")
        denied = self.check("lint", strict, "--format=json", status=1)
        errors = json.loads(denied)["errors"]
        denied_uses = [error["message"] for error in errors if error["code"] == "E0809"]
        self.assertTrue(any("deprecated function `old`" in item for item in denied_uses), errors)
        self.assertIn("unused value: keep the result", denied_uses)
        self.assertIn("E0805", {error["code"] for error in errors})

    def test_inspect(self):
        source = self.semantic_tooling_source()
        inspected = self.check("inspect", source)
        self.assertEqual(self.check("inspect", source), inspected)
        snapshot = json.loads(inspected)
        self.assertEqual(snapshot["schema_version"], 2)
        self.assertEqual(snapshot["files"][0]["package"], "tooling")
        symbols = {symbol["qualified_name"]: symbol for symbol in snapshot["symbols"]}
        self.assertIs(symbols["tooling.private_check"]["is_pub"], False)
        self.assertEqual(symbols["tooling.legacy"]["type"], "fn(i64) -> i64")
        self.assertEqual(symbols["tooling.REQUEST"]["type"], "i64")

        dependency = self.write("dependency.kova", "package dependency\n\nfn failed() -> i64 { missing }\n")
        consumer = self.write("dependent.kova", "package dependent\nimport dependency\nfn entry() {}\n")
        errors = json.loads(self.check("inspect", consumer, status=1))["diagnostics"]
        self.assertTrue(any(
            d["code"] == "E0201" and self.root / d["file"] == dependency
            and (d["line"], d["col"]) == (3, 22)
            for d in errors
        ), errors)

    def test_stage0_shared_library(self):
        bootstrap = self.require_bootstrap()
        library = self.root / shared_library_name("keel_demo_stage0")
        header = self.root / "keel_demo_stage0.h"
        self.check("build", "--shared", FIXTURES / "c_abi_shared_lib.kova",
                   "-o", library, "--emit-c-header", header, compiler=bootstrap)
        self.assertTrue(library.is_file(), library)
        self.assertTrue(header.is_file(), header)
        self.assertIn("int64_t keel_fib_runtime(int64_t n);", header.read_text(encoding="utf-8"))

    @unittest.skip("No public ABI for QueryEngine queries, publications, statistics, or cancellation")
    def test_query_engine(self):
        """Reuse on unrelated changes, invalidation and immutable old results, and negative dependencies.

        Also covers rejection of stale publications, cache counters, and independent
        subscriber cancellation while another subscriber retains the shared computation.
        """

    @unittest.skip("No public ABI for SemanticQuerySession artifacts, revisions, or publication")
    def test_semantic_query_session(self):
        """Metadata and artifact reuse across revisions, plus selective invalidation and cache counters.

        Also covers atomic replacement of a missing import result, target configuration
        in snapshot keys, and cancellation without publication.
        """

    def test_c_header_omits_unused_imported_record(self):
        bootstrap = self.require_bootstrap()
        self.write("c_dependency.kova", "@repr(.c)\npub struct DependencyOnly { value: u64 }\n")
        source = self.write("unqualified.kova", "import c_dependency\n@repr(.c)\npub struct Local { n: u64 }\n")
        header = self.root / "unqualified.h"
        self.check("emit-header", source, "-o", header, compiler=bootstrap)
        declarations = header.read_text(encoding="utf-8")
        self.assertIn("struct Local {", declarations)
        self.assertNotIn("DependencyOnly", declarations)

    def test_public_docs_omit_private_struct_fields(self):
        bootstrap = self.require_bootstrap()
        # The legacy doc command also consults KOVA for semantic analysis.
        docs = self.check("doc", self.semantic_tooling_source(stage0=True), compiler=bootstrap,
                          env={**os.environ, "KOVA": str(bootstrap)})
        self.assertIn("## Item", docs)
        self.assertIn("| `count` | `i64` |", docs)
        self.assertNotIn("hidden", docs)
        self.assertNotIn("private_check", docs)

    def test_lint_policy_on_local_rules(self):
        bootstrap = self.require_bootstrap()
        source = self.semantic_tooling_source(stage0=True)
        lint = self.check("lint", source, "--format=json", compiler=bootstrap)
        for rule in ("unused_variables", "unused_mut", "deprecated", "must_use"):
            self.assertEqual(lint.count(f'"rule":"{rule}"'), 1, lint)

        strict = self.write("strict.kova", """@forbid(unused_mut)
@deny(unused_variables)
package strict
fn check() -> i64 {
    @allow(unnecessary_mut, reason: "attempted override")
    let mut unchanged = 1
    let unused = 2
    @allow(unused_variables) let another = 3
    unchanged
}
""")
        denied = self.check("lint", strict, "--format=json", status=1, compiler=bootstrap)
        self.assertEqual(denied.count('"code":"E0809"'), 2, denied)
        self.assertIn("E0806", denied)
        self.assertIn("E0805", denied)

    def test_stage0_inspect_envelope(self):
        bootstrap = self.require_bootstrap()
        source = self.semantic_tooling_source(stage0=True)
        inspected = self.check("inspect", source, compiler=bootstrap)
        self.assertEqual(self.check("inspect", source, compiler=bootstrap), inspected)
        envelope = json.loads(inspected)
        self.assertEqual(envelope["kind"], "inspect")
        self.assertIsInstance(envelope["snapshot_id"], str)
        self.assertTrue(envelope["snapshot_id"])
        payload = envelope["payload"]
        self.assertEqual(payload["package"], "tooling")
        symbols = {symbol["name"]: symbol for symbol in payload["symbols"]}
        self.assertIs(symbols["private_check"]["public"], False)
        self.assertEqual(symbols["legacy"]["type"], "fn(i64) -> i64")
        self.assertEqual(payload["context_keys"], [])

        dependency = self.write("dependency.kova", "package dependency\n\nfn failed() -> i64 { missing }\n")
        consumer = self.write("dependent.kova", "package dependent\nimport dependency\nfn entry() {}\n")
        output = self.check("inspect", consumer, status=1, compiler=bootstrap)
        errors = json.loads(output)["payload"]["diagnostics"]
        self.assertTrue(any(
            d["code"] == "E0201" and Path(d["file"]) == dependency
            and (d["line"], d["col"]) == (3, 22)
            for d in errors
        ), errors)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("compiler", type=Path, help="path to the public kova executable")
    parser.add_argument("--bootstrap", type=Path, help="path to the legacy kova-bootstrap executable")
    options, unittest_args = parser.parse_known_args()
    ToolingFFI.compiler = options.compiler.resolve(strict=True)
    bootstrap_name = "kova-bootstrap.exe" if os.name == "nt" else "kova-bootstrap"
    bootstrap = options.bootstrap or options.compiler.with_name(bootstrap_name)
    if bootstrap.is_file() and os.access(bootstrap, os.X_OK):
        ToolingFFI.bootstrap = bootstrap.resolve()
    elif options.bootstrap is not None and bootstrap.exists():
        parser.error(f"bootstrap is not an executable file: {bootstrap}")
    unittest.main(argv=[sys.argv[0], "-v", *unittest_args])
