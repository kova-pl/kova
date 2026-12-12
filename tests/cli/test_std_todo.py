#!/usr/bin/env python3
"""Check the std.todo intrinsic, including cache reuse across build profiles."""

from pathlib import Path
import subprocess
import sys
import tempfile


PROGRAM = """package main

struct Boxed { number: i64 }

fn condition() -> i64 { if std.todo("if") { return 1 } return 0 }
fn looping() { while std.todo("while") {} }
fn left(b: bool) -> bool { return std.todo("left") || b }
fn and_rhs(a: bool) -> bool { return a && std.todo("and") }
fn or_rhs(a: bool) -> bool { return a || std.todo("or") }
fn addition() -> i32 { return 1 + std.todo("add") }
fn record() -> Boxed { std.todo("record") }
fn explicit() -> Result[i64, String] { return std.todo("explicit") }
fn select_value(ok: bool) -> String {
    return if ok { "ready" } else { std.todo("branch") }
}
fn choose(ok: bool) -> i64 {
    let value = match ok { true => std.todo("match"), false => 7 }
    return value
}
fn main() -> i64 {
    assert_eq(and_rhs(false), false)
    assert_eq(or_rhs(true), true)
    assert_eq(select_value(true), "ready")
    assert_eq(choose(false), 7)
    let message = "unfinished main"
    std.todo(message)
}
"""


def main():
    compiler = Path(sys.argv[1]).resolve(strict=True)
    with tempfile.TemporaryDirectory() as directory:
        source = Path(directory) / "main.kova"
        output = Path(directory) / "app"

        def run(*args, success=True, diagnostic=""):
            result = subprocess.run(args, cwd=directory, text=True, capture_output=True, timeout=240)
            message = result.stdout + result.stderr
            assert (result.returncode == 0) == success and diagnostic in message, (args, message)

        source.write_text(PROGRAM)
        run(compiler, "check", source)
        run(compiler, "build", source, "-o", output)
        run(output, success=False, diagnostic="unfinished main")
        output.unlink()
        for flags in [("--release", "-O0"), ("--release",)]:
            run(compiler, "build", source, *flags, "-o", output, success=False, diagnostic="E1906")
            assert not output.exists()
        source.write_text('fn main() -> i64 { let x = std.todo("inferred") }')
        run(compiler, "build", source, "-o", output)
        run(output, success=False, diagnostic="inferred")
        source.write_text('fn main() -> i64 { return std.todo(123) }')
        run(compiler, "check", source, success=False, diagnostic="E0202")
        source.write_text('fn todo() -> i64 { return 1 }\nfn main() -> i64 { return todo() }')
        run(compiler, "build", source, "--release", "-o", output)

        generic = 'fn unused[T](x: T) -> T { std.todo("unused") }\nfn main() -> i64 { return 0 }'
        source.write_text(generic)
        run(compiler, "check", source)
        run(compiler, "build", source, "--release", "-o", output, success=False, diagnostic="E1906")
        source.write_text('@cfg(target_os: "inactive")\n' + generic)
        run(compiler, "build", source, "--release", "-o", output)
        (source.parent / "library.kova").write_text("package library\npub fn todo() -> i64 { return 0 }")
        source.write_text("package main\nimport library as std\n"
                          "fn unused[T](x: T) -> i64 { return std.todo() }\n"
                          "fn main() -> i64 { return std.todo() }")
        run(compiler, "build", source, "--release", "-o", output)
        run(output)


if __name__ == "__main__":
    main()
