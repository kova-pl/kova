"""Black-box counterparts to the assertions in test_llvm_ir_contracts.cpp.

Run with the built keelc and, optionally, --llvm-opt pointing to LLVM's opt.
The coverage gaps below identify assertions that need the internal helpers.
"""

import argparse
import os
from pathlib import Path
import re
from shutil import which
import subprocess
from tempfile import TemporaryDirectory


SOURCE = """\
trait Read { fn get(self) -> i64 }
struct Counter { n: i64 }
impl Read for Counter { fn get(self) -> i64 { return self.n } }
extern "c" fn opaque_clobber()

fn known_receiver() -> i64 {
    let value: dyn Read = Counter { n: 4 }
    return value.get()
}
fn opaque_receiver(value: dyn Read) -> i64 { return value.get() }
fn dispatch_twice(value: dyn Read) -> i64 {
    let first = value.get()
    unsafe { opaque_clobber() }
    return first + value.get()
}

struct Payload { a: i64; b: i64; c: i64 }
@repr(.packed)
struct Packed { pad: u8; wide: i64 }
fn sync_increment(n: i32) -> i32 { return n + 1 }
fn modal_borrows(dst: ref mut Payload, src: ref frozen Payload, packed: ref mut Packed) -> ref mut Payload {
    dst.a = src.a + packed.wide
    return dst
}
fn slice_accepts_empty(bytes: []u8) -> i64 { return bytes.len() }
fn empty_slice() -> i64 {
    let bytes: []u8 = []
    return slice_accepts_empty(bytes)
}

@align(16)
struct Fresh { a: i64; b: i64; c: i64; d: i64 }
fn allocate_unique() -> ref Fresh { return new Fresh { a: 1, b: 2, c: 3, d: 4 } }

fn copy_wire_view(index: i64, other: i64, value: u8) -> u8 {
    let mut bytes: [64]u8 = [BYTE_VALUES]
    bytes[index] = value
    return bytes[other]
}
fn guarded_add(n: i32) -> i32 {
    if n >= -100 && n <= 100 { return n + 3 }
    return 0
}
""".replace("BYTE_VALUES", ", ".join(map(str, range(64))))

# Both inputs have identical operations and vector width. The only difference
# that affects alias analysis is the explicit declaration and use of the scopes.
SAXPY = """\
define void @{symbol}({{ ptr, i64 }} %dst, {{ ptr, i64 }} %src, float %a) {{
entry:
  %dst.ptr = extractvalue {{ ptr, i64 }} %dst, 0
  %src.ptr = extractvalue {{ ptr, i64 }} %src, 0
{declare_scopes}  br label %loop
loop:
  %i = phi i64 [ 0, %entry ], [ %next, %loop ]
  %src.gep = getelementptr inbounds float, ptr %src.ptr, i64 %i
  %dst.gep = getelementptr inbounds float, ptr %dst.ptr, i64 %i
  %x = load float, ptr %src.gep, align 4{src_metadata}
  %y = load float, ptr %dst.gep, align 4{dst_metadata}
  %ax = fmul float %a, %x
  %sum = fadd float %ax, %y
  store float %sum, ptr %dst.gep, align 4{dst_metadata}
  %next = add nuw nsw i64 %i, 1
  %more = icmp ult i64 %next, 64
  br i1 %more, label %loop, label %exit, !llvm.loop !{loop_metadata}
exit:
  ret void
}}
"""

SSA = r'%(?:"[^"\n]+"|[-.$\w]+)'
LOAD = rf"^  ({SSA}) = load "
OVERFLOW_I32 = "@llvm.sadd.with.overflow.i32("

COVERAGE_GAPS = (
    "Parameter contracts: mutable and packed noalias, shared/empty-slice readonly at "
    "contract application, frozen-load !invariant.load, and the packed-place parameter "
    "and split slice-pointer ABI are internal. Public IR shows optimized borrow effects, "
    "byte-aligned packed access and an empty slice accepted as a fat value.",
    "FreshUnique: noalias, nonnull, align(16), and dereferenceable(32) on the return "
    "cannot be asserted on the public fresh allocation. It exposes noundef after optimization.",
    "Scoped SIMD: opt can compare the two kernels, but the scopes in its input are explicit "
    "fixture metadata. This does not test Keel's scope construction or attachment.",
    "Coroutine/FFI: crossing-borrow ownership None, the exact attribute sets for crossing "
    "slice pointer/length and readonly slots, the prefix slot's noalias, the FFI slot exemption, "
    "and presence/absence of alias.scope before/after suspension need the internal tracker "
    "and contract builder.",
    "Raw bytes/optimization: byte-array storage and memcpy are visible. The RawByte type "
    "helper, exact scalar-pass scheduling predicate and O0 aggressive-inline budget "
    "predicate have no direct CLI observation.",
    "KIR ATTR parser: there is no CLI input for these directives. The max/negative/out-of-range "
    "and missing-function rejections, unchanged map/arity, and accepted readonly, exclusive, "
    "packed/alignment, unique, pure and cross-suspend descriptor state remain uncovered.",
    "Known receiver: the source-level dyn conversion passes through a local. The CLI shows "
    "the immutable table and invariant slot load, but not the positive !nonnull and !noundef "
    "of the direct make_dyn operand used by the KIR fixture.",
)


def run(work, *command):
    env = {
        **os.environ,
        "TMPDIR": str(work),
        "TMP": str(work),
        "TEMP": str(work),
        "KEEL_CACHE_DIR": str(work / "cache"),
        "KEEL_GLOBAL_CACHE_DIR": str(work / "global-cache"),
        "KEEL_LOCAL_CACHE_DIR": str(work / "local-cache"),
    }
    result = subprocess.run(command, cwd=work, env=env, capture_output=True, text=True, timeout=120)
    if result.returncode:
        raise AssertionError(f"{command} exited with {result.returncode}\n{result.stderr}\n{result.stdout}")
    return result.stdout


def llvm_opt(compiler):
    # CTest can pass the tool explicitly. The public compiler and its stage1
    # alias also have the configured LLVM_DIR in the adjacent build cache.
    tool = "opt.exe" if os.name == "nt" else "opt"
    for directory in (compiler.parent, compiler.parent.parent):
        cache = directory / "CMakeCache.txt"
        if cache.is_file():
            llvm_dir = re.search(r"^LLVM_DIR:\w+=(.+)$", cache.read_text(encoding="utf-8"), re.M)
            if llvm_dir:
                candidate = Path(llvm_dir[1]) / "../../../bin" / tool
                if candidate.is_file():
                    return candidate.resolve()
    return which(tool)


def function(ir, symbol):
    match = re.search(rf"^define ([^\n]+) @{re.escape(symbol)}\(([^\n]*)\)[^\n]* \{{\n(.*?)^\}}$",
                      ir, re.M | re.S)
    assert match, f"missing LLVM definition for {symbol}"
    return match.groups()


def test_param_and_scalar_signature_invariants(debug, optimized):
    result, params, _ = function(debug, "keel_fn_sync_increment")
    assert result == "i32" and re.fullmatch(rf"i32 {SSA}", params), (result, params)

    result, params, body = function(debug, "keel_fn_modal_borrows")
    packed = params.rsplit(", ", 1)[1]
    assert "align" not in packed.split(), packed
    assert re.search(r"\bload i64, ptr [^,]+, align 1\b", body), body
    assert "noalias" not in result.split(), result

    _, params, _ = function(optimized, "keel_fn_modal_borrows")
    dst, src, _ = re.split(r", (?![^()]*\))", params)
    assert "readonly" not in dst.split(), dst
    assert "readonly" in src.split() and "noalias" not in src.split(), src

    _, params, _ = function(debug, "keel_fn_slice_accepts_empty")
    assert re.fullmatch(rf"\{{ ptr, i64 \}} {SSA}", params), params
    _, _, body = function(debug, "keel_fn_empty_slice")
    assert "store { ptr, i64 } zeroinitializer" in body, body
    assert "call i64 @keel_fn_slice_accepts_empty({ ptr, i64 }" in body, body
    _, _, body = function(optimized, "keel_fn_empty_slice")
    assert "ret i64 0" in body, body


def test_fresh_unique_return(optimized):
    result, _, body = function(optimized, "keel_fn_allocate_unique")
    assert "noundef" in result.split() and result.endswith(" ptr"), result
    allocated = re.search(rf"^  ({SSA}) = .*call ptr @keel_arena_alloc\(ptr null, i64 32\)", body, re.M)
    assert allocated, body
    assert re.search(rf"^  ret ptr {re.escape(allocated[1])}$", body, re.M), body


def test_scoped_noalias_unlocks_zero_memcheck_simd(work, opt):
    scoped = "saxpy_mvs_noalias"
    conservative = "saxpy_conservative_c"
    ir = "declare void @llvm.experimental.noalias.scope.decl(metadata)\n\n"
    ir += SAXPY.format(
        symbol=scoped,
        declare_scopes="  call void @llvm.experimental.noalias.scope.decl(metadata !4)\n"
                       "  call void @llvm.experimental.noalias.scope.decl(metadata !5)\n",
        src_metadata=", !alias.scope !5, !noalias !4",
        dst_metadata=", !alias.scope !4, !noalias !5",
        loop_metadata=6,
    )
    ir += SAXPY.format(symbol=conservative, declare_scopes="", src_metadata="", dst_metadata="", loop_metadata=9)
    ir += '''
!1 = distinct !{!1, !"slice domain"}
!2 = distinct !{!2, !1, !"dst_mut_slice"}
!3 = distinct !{!3, !1, !"src_ro_slice"}
!4 = !{!2}
!5 = !{!3}
!6 = distinct !{!6, !7, !8}
!7 = !{!"llvm.loop.vectorize.enable", i1 true}
!8 = !{!"llvm.loop.vectorize.width", i32 4}
!9 = distinct !{!9, !7, !8}
'''
    (work / "saxpy.ll").write_text(ir, encoding="utf-8")
    run(work, opt, "-passes=verify", "-disable-output", "saxpy.ll")
    optimized = run(work, opt, "-passes=default<O2>,verify", "-S", "saxpy.ll", "-o", "-")
    for symbol, expect_memcheck in ((scoped, False), (conservative, True)):
        _, _, body = function(optimized, symbol)
        assert re.search(LOAD + r"<4 x float>", body, re.M), f"{symbol} did not vectorize\n{body}"
        memcheck = re.search(rf"^  {SSA} = icmp \w+ ptr ", body, re.M)
        assert bool(memcheck) == expect_memcheck, f"{symbol} pointer overlap check\n{body}"


def dispatch_slots(body):
    before, clobber, after = body.partition("call void @opaque_clobber()")
    assert clobber, body
    slots = [re.findall(rf"\bcall i64 ({SSA})\(ptr\b", part) for part in (before, after)]
    assert all(len(part) == 1 for part in slots), body
    return slots[0][0], slots[1][0]


def test_dyn_vtable_invariant_load_eliminates_reload(debug, optimized):
    _, _, before = function(debug, "keel_fn_dispatch_twice")
    first, second = dispatch_slots(before)
    assert first != second, before
    for slot in (first, second):
        assert re.search(rf"^  {re.escape(slot)} = load ptr, .* !invariant\.load !\d+", before, re.M), before

    _, _, after = function(optimized, "keel_fn_dispatch_twice")
    first, second = dispatch_slots(after)
    assert first == second and re.findall(LOAD, after, re.M) == [first], after
    assert re.search(rf"^  {re.escape(first)} = load ptr, .* !invariant\.load !\d+", after, re.M), after


def test_raw_byte_provenance_and_optimization(debug, o2, o3):
    _, _, copy = function(o2, "keel_fn_copy_wire_view")
    storage = re.search(rf"^  ({SSA}) = alloca \[64 x i8\], align (\d+)$", copy, re.M)
    assert storage, copy
    assert re.search(rf"\bcall void @llvm\.memcpy\.p0\.p0\.i64\(ptr [^,]*\balign {storage[2]} [^,]*"
                     rf"{re.escape(storage[1])}, ptr [^,]*\balign 1 [^,]+, i64 64, i1 false\)", copy), copy

    _, _, guarded = function(debug, "keel_fn_guarded_add")
    assert OVERFLOW_I32 in guarded and "@keel_trap" in guarded, guarded
    for ir in (o2, o3):
        _, _, guarded = function(ir, "keel_fn_guarded_add")
        _, _, unguarded = function(ir, "keel_fn_sync_increment")
        assert OVERFLOW_I32 not in guarded and "@keel_trap" not in guarded, guarded
        assert OVERFLOW_I32 in unguarded and "@keel_trap" in unguarded, unguarded


def test_backend_vtable_provenance(debug):
    _, _, known = function(debug, "keel_fn_known_receiver")
    _, _, opaque = function(debug, "keel_fn_opaque_receiver")
    table = re.search(r'\binsertvalue [^\n]+, ptr (@"[^"\n]+"), 1\b', known)
    assert table, known
    assert re.search(rf"^{re.escape(table[1])} = internal unnamed_addr constant ", debug, re.M), table[1]

    for body in (known, opaque):
        slots = re.findall(rf"\bcall i64 ({SSA})\(ptr\b", body)
        assert len(slots) == 1, body
        load = re.search(rf"^  {re.escape(slots[0])} = load ptr, .*$", body, re.M)
        assert load and "!invariant.load" in load[0], body
    assert "!nonnull" not in opaque and "!noundef" not in opaque, opaque


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("compiler", type=Path)
    parser.add_argument("--llvm-opt", type=Path)
    args = parser.parse_args()
    compiler = args.compiler.resolve()
    opt = args.llvm_opt.resolve() if args.llvm_opt else llvm_opt(compiler)
    if not opt:
        parser.error("LLVM opt is required for IR verification and the O2 SAXPY comparison. Pass --llvm-opt.")

    with TemporaryDirectory(prefix="keel-llvm-ir-contracts-") as directory:
        work = Path(directory)
        (work / "contracts.keel").write_text(SOURCE, encoding="utf-8")
        modules = []
        for level in (0, 2, 3):
            ir = run(work, compiler, "check", "contracts.keel", "--emit-llvm", f"--opt={level}")
            path = work / f"contracts-o{level}.ll"
            path.write_text(ir, encoding="utf-8")
            run(work, opt, "-passes=verify", "-disable-output", path)
            modules.append(ir)
        debug, o2, o3 = modules

        test_param_and_scalar_signature_invariants(debug, o2)
        test_fresh_unique_return(o2)
        test_scoped_noalias_unlocks_zero_memcheck_simd(work, opt)
        test_dyn_vtable_invariant_load_eliminates_reload(debug, o2)
        test_raw_byte_provenance_and_optimization(debug, o2, o3)
        test_backend_vtable_provenance(debug)

    print("LLVM IR contract checks passed.")
    for gap in COVERAGE_GAPS:
        print(f"Coverage gap: {gap}")


if __name__ == "__main__":
    main()
