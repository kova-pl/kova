import os
from pathlib import Path
import subprocess
import sys
import tempfile


compiler = Path(sys.argv[1]).resolve()
fixtures = Path(__file__).resolve().parent / "stage1_conformance"
suffix = ".exe" if os.name == "nt" else ""


def run(*args, cwd, status=0):
    result = subprocess.run(args, cwd=cwd, text=True, capture_output=True)
    if result.returncode != status:
        raise AssertionError(f"{args}: exit {result.returncode}\n{result.stdout}{result.stderr}")
    return result.stdout


with tempfile.TemporaryDirectory(prefix="keel-bridge-catch-") as tmp:
    work = Path(tmp)
    for case in ("s1_pos_catch_match_resilience", "s1_pos_catch_match_island"):
        source = fixtures / (case + ".keel")
        expectation = source.with_suffix(".stdout")
        expected = expectation.read_text(encoding="utf-8") if expectation.exists() else ""
        for opt in ("--opt=0", "--release"):
            for linker in ("lld", "stage1"):
                output = work / (linker + suffix)
                run(compiler, "build", source, "-o", output, opt,
                    "--linkage=static", f"--linker={linker}", "--verify-llvm", cwd=work)
                assert run(output, cwd=work) == expected, (case, opt, linker)
            print(f"PASS {case} {opt} (legacy and Stage-1 link)")

    entry = work / "entry.kova"
    entry.write_text(
        'extern "c" fn keel_argc() -> i64\n'
        'extern "c" fn keel_argv(index: i64) -> String\n'
        'extern "c" fn keel_str_byte_len(value: String) -> i64\n'
        'fn main() -> i64 { let value = unsafe { keel_argv(1) }; println(value);\n'
        '    print_i64(unsafe { keel_str_byte_len(value) }); return unsafe { keel_argc() } }\n',
        encoding="utf-8",
    )
    for linker in ("lld", "stage1"):
        output = work / (linker + suffix)
        ir = run(compiler, "build", entry, "-o", output, f"--linker={linker}", "--linkage=static", "--emit-llvm", cwd=work)
        if linker == "stage1":
            assert 'source_filename = "module.kova"' in ir
            assert 'call ptr @"keel_argv"' in ir and 'call i64 @"keel_str_byte_len"(ptr' in ir
        assert run(output, "Bridge argument", cwd=work, status=2) == "Bridge argument\n15\n"

    scalar = work / "scalar.kova"
    scalar.write_text(
        'fn double(n: i64) -> i64 { return n + n }\n'
        'fn unexpected() -> bool { println("unexpected"); return true }\n'
        'fn adjust(n: i64) -> i64 {\n'
        '    if n < 0 { return 0 } else {\n'
        '        let doubled = double(n)\n'
        '        if !(doubled != 42) && (doubled == 42 || unexpected()) { return doubled }\n'
        '    }\n'
        '    return n\n'
        '}\n'
        'fn main() -> i64 { println("typed"); print_i64(adjust(21));\n'
        '    print_i64(adjust(7)); print_i64(adjust(0 - 1)); return 7 }\n',
        encoding="utf-8",
    )
    output = work / ("scalar" + suffix)
    for flags in (("--linker=stage1", "--opt=0"), ("--linker=stage1", "--release"), ("--release",)):
        ir = run(compiler, "build", scalar, *flags, "--emit-llvm", "-o", output, cwd=work)
        assert 'source_filename = "module.kova"' in ir
        assert 'define i32 @"main"(' in ir and '@"keel_fn_double"' in ir
        assert 'icmp slt i64' in ir and 'icmp eq i64' in ir and 'br i1' in ir
        assert run(output, cwd=work, status=7) == "typed\n42\n7\n0\n"

    control_flow = work / "control-flow.kova"
    control_flow.write_text(
        'struct Pair { left: i64, right: i64 }\n'
        'fn first() -> i64 { println("right first"); return 3 }\n'
        'fn second() -> i64 { println("left second"); return 4 }\n'
        'fn wrap(pair: Pair) -> Option[Pair] { return Some(pair) }\n'
        'fn main() -> i64 {\n'
        '    let pair = Pair { right: first(), left: second() }\n'
        '    let updated = Pair { ..pair, right: 9 }\n'
        '    let _wrapped = wrap(updated)\n'
        '    let mut total = pair.left\n'
        '    let mut i = 0\n'
        '    while i < updated.right {\n'
        '        i += 1\n'
        '        if i == 2 { continue }\n'
        '        if i == pair.right { break }\n'
        '        total += i\n'
        '    }\n'
        '    let text = "verified " ++ "LLVM"\n'
        '    if text == "verified LLVM" { println(text) }\n'
        '    return total\n'
        '}\n',
        encoding="utf-8",
    )
    output = work / ("control-flow" + suffix)
    for flags in (("--linker=stage1", "--opt=0"), ("--release",)):
        ir = run(compiler, "build", control_flow, *flags, "--emit-llvm", "-o", output, cwd=work)
        assert 'source_filename = "module.kova"' in ir
        assert 'insertvalue' in ir and 'load i64, ptr' in ir and '@"keel_str_value_concat"' in ir
        assert run(output, cwd=work, status=5) == "right first\nleft second\nverified LLVM\n"

    cleanup = work / "cleanup.kova"
    cleanup.write_text(
        'fn input(ok: bool) -> Result[i64, i64] {\n'
        '    if ok { return Ok(42) }\n'
        '    return Err(7)\n'
        '}\n'
        'fn forward(ok: bool) -> Result[i64, i64] {\n'
        '    defer println("outer")\n'
        '    let value = if true { defer println("inner"); try input(ok) } else { 0 }\n'
        '    return Ok(value)\n'
        '}\n'
        'fn main() -> i64 {\n'
        '    if let Err(code) = forward(false) { print_i64(code) }\n'
        '    if let Ok(value) = forward(true) { print_i64(value) }\n'
        '    let mut i = 0\n'
        '    defer print_i64(i)\n'
        '    defer { defer println("nested"); println("return"); i = 9 }\n'
        '    while i < 3 {\n'
        '        defer print_i64(i)\n'
        '        i += 1\n'
        '        if i == 2 { continue }\n'
        '        if i == 3 { break }\n'
        '    }\n'
        '    let saved = if i == 3 { defer { i = 5 }; i } else { 0 }\n'
        '    print_i64(saved)\n'
        '    return i\n'
        '}\n',
        encoding="utf-8",
    )
    for linker in ("lld", "stage1"):
        output = work / (linker + suffix)
        ir = run(compiler, "build", cleanup, "-o", output, "--opt=0",
                 f"--linker={linker}", "--emit-llvm", "--verify-llvm", cwd=work)
        if linker == "stage1":
            assert 'source_filename = "module.kova"' in ir
        assert run(output, cwd=work, status=5) == (
            "inner\nouter\n7\ninner\nouter\n42\n1\n2\n3\n3\nreturn\nnested\n9\n"
        )

    slices = work / "slices.kova"
    slices.write_text(
        'fn texts() -> []String { return ["a\\0b", "right"] }\n'
        'fn main() -> i64 {\n'
        '    let values = texts()\n'
        '    print_i64(values.len())\n'
        '    let text = values[0]\n'
        '    print_i64(text.len())\n'
        '    print_i64(text[1] as i64)\n'
        '    print_i64(text[2] as i64)\n'
        '    println(values[1])\n'
        '    return 0\n'
        '}\n',
        encoding="utf-8",
    )
    for linker in ("lld", "stage1"):
        output = work / (linker + suffix)
        ir = run(compiler, "build", slices, "-o", output, "--opt=0",
                 f"--linker={linker}", "--emit-llvm", "--verify-llvm", cwd=work)
        if linker == "stage1":
            assert 'source_filename = "module.kova"' in ir
        assert run(output, cwd=work) == "2\n3\n0\n98\nright\n"

    closure = work / "closure.kova"
    closure.write_text(
        'fn make_adder(base: i64) -> fn(i64) -> i64 {\n'
        '    return |offset: i64| -> i64 { return base + offset }\n'
        '}\n'
        'fn main() -> i64 {\n'
        '    let add = make_adder(37)\n'
        '    print_i64(add(5))\n'
        '    return 0\n'
        '}\n',
        encoding="utf-8",
    )
    for linker in ("lld", "stage1"):
        output = work / (linker + suffix)
        ir = run(compiler, "build", closure, "-o", output, "--opt=0",
                 f"--linker={linker}", "--emit-llvm", "--verify-llvm", cwd=work)
        if linker == "stage1":
            assert 'source_filename = "module.kova"' in ir
        assert run(output, cwd=work) == "42\n"

    memory = work / "memory.kova"
    memory.write_text(
        'import std.mem.{ArenaMgr}\n'
        'fn choose(arena: ArenaMgr, early: bool) -> i64 {\n'
        '    let value = with (mem: arena) {\n'
        '        defer println("deferred")\n'
        '        if early { return 1 }\n'
        '        2\n'
        '    }\n'
        '    return value\n'
        '}\n'
        'fn main() -> i64 {\n'
        '    let arena = ArenaMgr.try_create(4096) orelse { return 3 }\n'
        '    defer arena.destroy()\n'
        '    print_i64(choose(arena, true))\n'
        '    print_i64(choose(arena, false))\n'
        '    return 0\n'
        '}\n',
        encoding="utf-8",
    )
    for linker in ("lld", "stage1"):
        output = work / (linker + suffix)
        ir = run(compiler, "build", memory, "-o", output, "--opt=0",
                 f"--linker={linker}", "--emit-llvm", "--verify-llvm", cwd=work)
        if linker == "stage1":
            assert 'source_filename = "module.kova"' in ir
            assert 'call void @"keel_evidence_mem_pop"' in ir
        assert run(output, cwd=work) == "deferred\n1\ndeferred\n2\n"

    exported = work / "exported.kova"
    exported.write_text(
        '@export(symbol: "bridge_answer")\n'
        'fn answer(text: String, n: i64) -> String {\n'
        '    if n == 42 { return text ++ " world" }; return "wrong"\n'
        '}\n'
        'fn main() { println(answer("hello", 42)) }\n',
        encoding="utf-8",
    )
    output = work / ("exported" + suffix)
    for flags in (("--linker=stage1", "--opt=0"), ("--release",)):
        ir = run(compiler, "build", exported, *flags, "--emit-llvm", "-o", output, cwd=work)
        assert 'source_filename = "module.kova"' in ir
        assert 'ptr @"bridge_answer"(ptr %arg.0, i64 %arg.1)' in ir
        assert '@"keel_str_value_borrow_cstr"' in ir and '@"keel_str_value_address"' in ir
        assert run(output, cwd=work) == "hello world\n"
