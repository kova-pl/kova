"""Win64 differential execution. Run in an x64 VS shell with llvm-readobj on PATH."""

import os
from pathlib import Path
import platform
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]
KOVA = Path(os.environ.get("KOVA_BIN", ROOT / "build" / "kova.exe")).resolve()


@unittest.skipUnless(os.name == "nt" and platform.machine().lower() in ("amd64", "x86_64"),
                     "requires native x64 Windows")
class Win64Execution(unittest.TestCase):
    def compare(self, source, status, stdout=b"", *, strict=True, inspect=(), trap=False):
        with tempfile.TemporaryDirectory(dir=ROOT / "build") as work:
            src = Path(work) / "case.kova"
            src.write_text(source, encoding="utf-8")
            obj = src.with_suffix(".obj")
            env = dict(os.environ, KOVA_NO_CACHE="1")
            backends = ["llvm", "direct"]
            if strict:
                backends.append("direct-strict")
            for backend in backends:
                exe = src.with_name(backend + ".exe")
                build = subprocess.run(
                    [KOVA, "build", src, "--backend=" + backend, f"--keep-obj={obj}", "-o", exe],
                    cwd=ROOT, env=env, capture_output=True, timeout=250)
                self.assertEqual(build.returncode, 0, (backend, build.stdout, build.stderr))
                result = subprocess.run([exe], cwd=work, capture_output=True, timeout=15)
                if backend == "llvm":
                    reference = result
                    self.assertEqual(result.returncode, status, result.stderr)
                    self.assertEqual(result.stdout.replace(b"\r\n", b"\n"), stdout)
                else:
                    self.assertEqual((result.returncode, result.stdout),
                                     (reference.returncode, reference.stdout), backend)
                    if trap:
                        self.assertIn(b"runtime trap", result.stderr)
                        self.assertEqual(result.stderr, reference.stderr)
                if backend == "direct-strict" and inspect:
                    dump = subprocess.run(
                        ["llvm-readobj", "--file-headers", "--sections", "--relocations",
                         "--symbols", "--unwind", obj], check=True, capture_output=True,
                        text=True, timeout=30)
                    self.assertFalse(dump.stderr)
                    for marker in ("IMAGE_FILE_MACHINE_AMD64", "Name: .text", "Name: .pdata",
                                   "Name: .xdata", "IMAGE_REL_AMD64_REL32",
                                   "IMAGE_REL_AMD64_ADDR32NB", "SET_FPREG reg=RBP", *inspect):
                        self.assertIn(marker, dump.stdout)
                obj.unlink()

    def test_string(self):
        self.compare('fn main() -> i64 { println("Hello Windows") return 23 }',
                     23, b"Hello Windows\n", inspect=("Name: .rdata", "keel_println"))

    def test_extern_string_preserved(self):
        source = '''
extern "C" fn keel_arena_alloc(mgr: i64, size: i64) -> u64
extern "C" fn keel_str_value_copy(out: u64, data: String, len: i64, require_backing: u32)
extern "C" fn strcmp(a: String, b: String) -> i32
extern "C" fn strlen(s: String) -> i64

fn make_str(src: String, len: i64, require_backing: u32) -> String {
    let addr = unsafe { keel_arena_alloc(0, 24) }
    unsafe { keel_str_value_copy(addr, src, len, require_backing) }
    return unsafe { *ptr.from_addr[*const String](addr) }
}

fn echo_and_len(s: String, expected: String) -> i64 {
    println(s)
    if unsafe { strcmp(s, expected) } != 0 { return 100 }
    return unsafe { strlen(s) }
}

fn main() -> i64 {
    let short_s = make_str("short-sso", 9, 0)
    let long_s = make_str("long-non-inline-string-0123456789", 33, 0)
    let mut i: i64 = 0
    while i < 2 {
        if unsafe { strcmp(short_s, short_s) } != 0 { return 1 }
        if unsafe { strcmp(long_s, long_s) } != 0 { return 2 }
        i += 1
    }
    println(short_s)
    if unsafe { strcmp(short_s, "short-sso") } != 0 { return 3 }
    let short_len = echo_and_len(short_s, "short-sso")
    println(long_s)
    if unsafe { strcmp(long_s, "long-non-inline-string-0123456789") } != 0 { return 4 }
    let long_len = echo_and_len(long_s, "long-non-inline-string-0123456789")
    return short_len + long_len
}
'''
        expected_out = (
            b"short-sso\n"
            b"short-sso\n"
            b"long-non-inline-string-0123456789\n"
            b"long-non-inline-string-0123456789\n"
        )
        self.compare(source, 42, expected_out,
                     inspect=("keel_str_value_cstr", "keel_println"))

    def test_probe(self):
        self.compare("fn main() -> i64 { let a: [8192]u8 = [7;8192] "
                     "return builtin.to[i64](a[8191]) }", 7,
                     inspect=("IMAGE_REL_AMD64_REL32 __chkstk",))

    def test_vec(self):
        # The collections package currently requires LLVM fallback for globals.
        self.compare("import std.collections.{Vec}\nfn main() -> i64 { "
                     "let mut v = Vec[i64].new() v.push(17) return v.len() }", 1, strict=False)

    def test_native(self):
        cases = [
            ('fn fib(n: i64) -> i64 { if n < 2 { return n } return fib(n-1)+fib(n-2) } fn main() '
             '-> i64 { return fib(9) }', 34),
            ('fn main() -> i64 { let mut n: i64 = 0 while n < 5 { n += 1 } return if n == 5 { 31 }'
             ' else { 13 } }', 31),
            ('fn many(a:i64,b:i64,c:i64,d:i64,e:i64,f:i64) -> i64 { return a+b+c+d+e+f } fn main()'
             ' -> i64 { return many(1,2,3,4,5,6) }', 21),
            ('struct Big { a: i64, b: i64, c: i64, } fn make(x:i64) -> Big { return Big { a:x, '
             'b:x+1, c:x+2 } } fn total(v: Big) -> i64 { return v.a+v.b+v.c } fn main() -> i64 { '
             'return total(make(8)) }', 27),
            ('struct Small { a: i64, } fn make(x:i64) -> Small { return Small { a:x } } fn main() '
             '-> i64 { return make(7).a }', 7),
            ('extern "C" fn abs(x:i32) -> i32 fn main() -> i64 { return builtin.to[i64](unsafe { '
             'abs(-8) }) }', 8),
            ('fn mix(x:f64,n:i64,y:f64,z:f64) -> f64 { return (x+y)*z+builtin.lossy_to[f64](n) } '
             'fn main() -> i64 { let r = mix(3.0,2,4.0,5.0) if r > 10.0 { return '
             'builtin.lossy_to[i64](r) } return 0 }', 37),
            ('fn mix(x:f32,y:f32) -> f32 { return x*y } fn main() -> i64 { return '
             'builtin.lossy_to[i64](mix(4.0,5.0)) }', 20),
            ('fn main() -> i64 { let f = |x:i64| x+9 return f(4) }', 13),
            ('fn main() -> i64 { let y:i64 = 12 let f = |x:i64| x+y return f(5) }', 17),
            ('fn step(v:i64) -> Result[i64,i64] { if v == 0 { return Err(11) } return Ok(v) } fn '
             'twice(v:i64) -> Result[i64,i64] { let n = step(v)? return Ok(n*2) } fn main() -> i64'
             ' { let a = twice(0) catch e { e } let b = twice(6) catch { 1 } return a+b }', 23),
            ('fn main() -> i64 { let a: [4]i64 = [2,4,6,9] let s = a[1..4] return s[1] + s.len() }', 9),
        ]
        for source, expected in cases:
            with self.subTest(source=source):
                self.compare(source, expected)

    def test_checked_arithmetic(self):
        minimum = -(1 << 63)
        for op, a, b in [
            ("+", -minimum - 1, 1), ("-", minimum, 1), ("*", minimum, -1),
            ("/", 9, 0), ("%", 9, 0), ("/", minimum, -1),
            ("<<", 1, 64), (">>", 1, -1), ("%", minimum, -1),
        ]:
            with self.subTest(op=op, a=a, b=b):
                trapped = (op, b) != ("%", -1)
                self.compare(f"fn op(a:i64,b:i64) -> i64 {{ return a {op} b }} "
                             f"fn main() -> i64 {{ return op({a},{b}) }}",
                             101 if trapped else 0, trap=trapped)


if __name__ == "__main__":
    unittest.main()
