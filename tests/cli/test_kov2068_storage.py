"""Check only. Never execute probes over unknown storage."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile


IO = "import std.io.{WriteBuf}\n"
BYTES = "import std.bytes.{Bytes}\n"
DERIVE = """trait Inspect {
    pub fn inspect(self, x: MaybeUninit[i64]) -> i64 { return unsafe { x.assume_init() } }
}
@derive(Inspect)
struct Derived { tag: i64 }
"""
LINT = """import std.collections.{Vec}
fn probe() -> i64 {
    for i in 0..2 {
        let mut v = Vec[i64].new()
        v.push(i)
    }
    return unsafe { builtin.uninit[i64]() }
}
"""
DENIED = {
    "reverse_ptr": "fn raw(p: *const MaybeUninit[i64]) -> i64 { return unsafe { *builtin.ptr_cast[*const i64](p) } }",
    "reverse_bits": "fn raw(p: *mut MaybeUninit[u8]) -> *mut u8 { return unsafe { builtin.bitcast[*mut u8](p) } }",
    "reverse_method": "fn raw(p: *mut MaybeUninit[u8]) -> *mut u8 { return unsafe { p.bitcast[*mut u8]() } }",
    "reverse_addr": "fn raw(p: *const MaybeUninit[u8]) -> usize { return unsafe { builtin.addr(p) } }",
    "generic_ptr": """fn cast_slot[T](p: *const T) -> *const i64 { return unsafe { builtin.ptr_cast[*const i64](p) } }
fn raw(p: *const MaybeUninit[i64]) -> *const i64 { return cast_slot[MaybeUninit[i64]](p) }""",
    "generic_method": """fn cast_slot[T](p: *mut T) -> *mut u8 { return p.bitcast[*mut u8]() }
fn raw(p: *mut MaybeUninit[u8]) -> *mut u8 { return cast_slot[MaybeUninit[u8]](p) }""",
    "builtin_bitcast": "fn raw(p: *mut u8) -> *mut MaybeUninit[u8] { return builtin.bitcast[*mut MaybeUninit[u8]](p) }",
    "method_bitcast": "fn raw(p: *mut u8) -> *mut MaybeUninit[u8] { return p.bitcast[*mut MaybeUninit[u8]]() }",
    "builtin": "fn raw[T]() -> T { return unsafe { builtin.uninit[T]() } }",
    "assume": "fn raw(x: MaybeUninit[i64]) -> i64 { return unsafe(mem) { x.assume_init() } }",
    "write": "fn raw(mut x: MaybeUninit[i64]) -> void { unsafe { let _ = x.write(1) } }",
    "alias": """type Slot = MaybeUninit[i64]
fn raw(x: Slot) -> *const i64 { return unsafe { x.as_ptr() } }""",
    "mutable": "fn raw(mut x: MaybeUninit[i64]) -> *mut i64 { return unsafe { x.as_mut_ptr() } }",
    "slice": "fn raw(x: []MaybeUninit[i64]) -> void { unsafe { let _ = x.as_ptr() } }",
    "typed_load": "fn raw(a: i64) -> MaybeUninit[i64] { return unsafe { ptr_load[MaybeUninit[i64]](a, 0) } }",
    "address": "fn raw(a: usize) -> *mut MaybeUninit[i64] { return unsafe { ptr.from_addr[*mut MaybeUninit[i64]](a) } }",
    "specialize": """fn expose[T](s: []T) -> *const T { return s.as_ptr() }
fn raw(x: []MaybeUninit[i64]) -> void { let _ = expose[MaybeUninit[i64]](x) }""",
    "module_alias": """import std.mem.maybe_uninit as slots
fn raw() -> void { unsafe { let _ = slots.uninit[i64]() } }""",
    "renamed": """import std.mem.maybe_uninit.{assume_init as unwrap}
pub fn safe[T](x: MaybeUninit[T]) -> T { return unwrap[T](x) }""",
    "array": """import std.mem.maybe_uninit.{uninit_array}
fn raw() -> void { unsafe { let _ = uninit_array[u8, 8]() } }""",
    "convert": """import std.mem.maybe_uninit.{slice_assume_init}
fn raw(x: []MaybeUninit[u8]) -> []u8 { return unsafe { slice_assume_init[u8](x) } }""",
    "convert_mut": """import std.mem.maybe_uninit.{slice_assume_init_mut}
fn raw(x: []mut MaybeUninit[u8]) -> []mut u8 { return unsafe { slice_assume_init_mut[u8](x) } }""",
    "escape": """import std.mem.maybe_uninit.{assume_init}
fn raw() -> void { let f = assume_init }""",
    "trait_impl": """trait Storage { pub fn init(self) -> i64 }
struct MaybeMgr {}
impl Storage for MaybeMgr {
    pub fn init(self) -> i64 { return unsafe { builtin.uninit[i64]() } }
}""",
    "imported_specialization": """import gptr.{expose}
fn raw(x: []MaybeUninit[i64]) -> void { let _ = expose[MaybeUninit[i64]](x) }""",
    "derived": DERIVE,
    "derived_for": DERIVE.replace("x.assume_init()", "for i in 0..2 { return x.assume_init() }\n0"),
    "derived_while": DERIVE.replace("x.assume_init()", "while true { if true { return x.assume_init() } }\n0"),
    "reexport": """import relay.{Cursor}
fn raw(mut c: Cursor) -> void { unsafe { c.advance(1) } }""",
    "ptr": IO + "fn raw(mut w: WriteBuf) -> void { unsafe { let _ = w.unfilled_ptr() } }",
    "publish": IO + "fn raw(mut w: WriteBuf) -> void { unsafe { w.set_init(1) } }",
    "commit": BYTES + "fn raw(mut b: Bytes) -> void { unsafe { b.__assume_init_set_len(1) } }",
    "handle": BYTES + "fn raw(b: Bytes) -> void { unsafe { let _ = b.__runtime_handle_uninit() } }",
    "spare": BYTES + "fn raw(mut b: Bytes) -> void { unsafe { let _ = b.__as_uninit_mut_ptr() } }",
    "cross": "import wrapper.{bad}\nfn call(x: MaybeUninit[i64]) -> i64 { return bad[i64](x) }",
}
SCRATCH = BYTES + IO + """fn raw() -> bool {
    let mut owner = Bytes.with_capacity(8)
    owner.set_len(8)
    let mut w = WriteBuf.scratch(owner.as_mut_slice())
    ACTION
    return w.put_byte(1)
}"""
BORROW = {
    "scratch_drop": SCRATCH.replace("ACTION", "owner.drop()"),
    "scratch_realloc": SCRATCH.replace("ACTION", "owner.reserve(128)"),
    "scratch_mutate": SCRATCH.replace("ACTION", "owner.set_len(0)"),
    "scratch_escape": BYTES + IO + """fn raw() -> WriteBuf {
    let mut owner = Bytes.with_capacity(8)
    owner.set_len(8)
    return WriteBuf.scratch(owner.as_mut_slice())
}""",
}
ALLOWED = {
    "scratch_write": SCRATCH.replace("ACTION", "assert(w.put_byte(7))"),
    "no_derive": DERIVE.replace("@derive(Inspect)", ""),
    "checked": BYTES + IO + """fn fill(mut b: Bytes, dst: []mut u8) -> void {
    b.set_len(0)
    let mut w = WriteBuf.scratch(dst)
    let _ = w.put_byte(7)
}""",
    "unrelated": """struct Cursor {}
impl Cursor {
    fn set_len(self, n: i64) -> void {}
    fn advance_written(self) -> void {}
    fn assume_init(self) -> void {}
}
fn use_cursor(c: Cursor) -> void { c.set_len(1); c.advance_written(); c.assume_init() }""",
}


def check(compiler, path):
    result = subprocess.run([compiler, "check", path, "--format=json"], cwd=path.parent,
                            capture_output=True, text=True, timeout=90,
                            env=dict(os.environ, KOVA_NO_CACHE="1"), encoding="utf-8")
    data = json.loads(result.stdout)
    items = [d for part in [data, *data.get("targets", [])] for d in part.get("diagnostics", [])]
    return result.returncode, items


def main():
    compiler = Path(sys.argv[1]).resolve()
    root = Path(__file__).resolve().parents[2]
    for module in ("mem/maybe_uninit", "collections/array_vec", "bytes/bytes", "io/io",
                   "net/tcp", "net/udp", "tls/tls", "tls/sansio"):
        rc, items = check(compiler, root / "std" / (module + ".kova"))
        assert rc == 0, (module, items)

    with tempfile.TemporaryDirectory() as temp:
        directory = Path(temp)
        (directory / "relay.kova").write_text(
            "package relay\nimport std.io.{WriteBuf}\npub type Cursor = WriteBuf\n", encoding="utf-8")
        (directory / "gptr.kova").write_text(
            "package gptr\npub fn expose[T](s: []T) -> *const T { return s.as_ptr() }\n", encoding="utf-8")
        (directory / "wrapper.kova").write_text(
            "package wrapper\npub fn bad[T](x: MaybeUninit[T]) -> T { return unsafe { x.assume_init() } }\n",
            encoding="utf-8")
        lint = {"lint_on": LINT, "lint_off": LINT.replace("fn probe", "@allow(W0960, W0961)\nfn probe")}
        for name, body in {**DENIED, **BORROW, **ALLOWED, **lint}.items():
            path = directory / (name + ".kova")
            path.write_text(f"package probe_{name}\n{body}\nfn main() -> i64 {{ return 0 }}\n", encoding="utf-8")
            rc, items = check(compiler, path)
            errors = [d["code"] for d in items if d["severity"] == "error"]
            expected = [] if name in ALLOWED else ["E0223"]
            if name in {"reexport", "ptr", "publish"}:
                # Private cursor methods are absent from imported method tables.
                expected = ["E0201"]
            if name in BORROW:
                expected = ["E0712"]
            if name in {"commit", "handle", "spare"}:
                expected.append("E0925")
            assert (rc, sorted(errors)) == (int(bool(expected)), expected), (name, items)
            if name in lint:
                assert any(d["code"] == "W0961" for d in items) == (name == "lint_on"), items
            if name == "cross":
                assert any(d["package"] == "wrapper" and d["code"] == "E0223" for d in items), items


if __name__ == "__main__":
    main()
