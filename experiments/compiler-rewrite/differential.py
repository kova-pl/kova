"""Compare production function bodies with pinned pre-rewrite behavior.

Keep scanning and host environment deterministic. Run from any directory in
a checkout containing the base commit, or set KOVA_REFERENCE to its compiler/.
"""
import os
from pathlib import Path
import subprocess
import tempfile

root = Path(__file__).resolve().parents[2]
rev = "813560b7757974f99e0bba8cd746c916c444ee4c"


def reference(file):
    if "KOVA_REFERENCE" in os.environ:
        return (Path(os.environ["KOVA_REFERENCE"]) / file).read_text()
    return subprocess.check_output(
        ["git", "show", f"{rev}:compiler/{file}"], cwd=root, text=True
    )


def block(src, name):
    pos = src.index(name)
    return src[pos:src.index("\n}", pos) + 2] + "\n"


def eligible(src, name):
    fn = block(src, "fn stage1_pir_build_eligible")
    needle = 'unsafe { keel_env_get("KEEL_FRONTEND_CACHE") }'
    assert fn.count(needle) == 1
    return fn.replace("stage1_pir_build_eligible", name).replace(needle, "opts.cache")


lexer = (root / "compiler/lexer.kova").read_text()
driver = (root / "compiler/kova_s1_codegen.kova").read_text()
old_lex = reference("lexer.kova")
old_driver = reference("kova_s1_codegen.kova")
core = Path(__file__).with_name("core.kova").read_text()
for src, names in [(lexer, ["struct RewritePosition", "fn rewrite_line_position"]),
                   (driver, ["struct RewriteInputRequest", "fn rewrite_select_input"])]:
    for name in names:
        assert block(src, name) == block(core, name), name

# The scanner enumerates every sequence of 6 bytes over {CR, LF, ASCII, high byte}.
program = """package rewrite_parity
const BYTE_CR: i64 = 13
const BYTE_LF: i64 = 10

fn scan_at(_src: String, word: i64, offset: i64) -> i64 {
    let mut n = word
    let mut i: i64 = 0
    while i < offset {
        n = n / 4
        i += 1
    }
    if n % 4 == 0 { return 13 }
    if n % 4 == 1 { return 10 }
    if n % 4 == 2 { return 97 }
    return 200
}

struct CliOptions {
    backend: String,
    output_ok: bool,
    target: String = "",
    emit_llvm: bool = false,
    emit_obj: bool = false,
    hotpatch_socket: String = "",
    kir_path: String,
    probe: String,
    hotpatch: bool,
    cache: String,
}
// This parity matrix covers non-object requests. The production
// object planner is exercised separately by test_direct_backend.py.
enum Stage1BackendOperation { Object }
enum Stage1BackendRoute { DirectX86 }
struct Stage1BackendPlan { route: Stage1BackendRoute, }
fn stage1_backend_plan(opts: CliOptions, op: Stage1BackendOperation, inspect: bool,
                       obj: String, libs: String, archive: bool, shared: bool, tls: bool, metadata: bool) -> Stage1BackendPlan {
    assert_msg(false, "non-object input reached object planning")
    return Stage1BackendPlan { route: Stage1BackendRoute.DirectX86 }
}
fn wasm_target(target: String) -> bool { return target == "wasm32" }
fn frontend_cache_outputs_eligible(opts: CliOptions) -> bool { return opts.output_ok && !opts.emit_llvm }
"""
program += block(old_lex, 'fn is_newline') + block(old_lex, 'struct LexPosition')
program += block(old_lex, 'fn lex_position_after').replace('lex_position_after','baseline_position')
program += lexer[lexer.index("struct RewritePosition"):lexer.index("fn lex_block_comment")]
program += driver[driver.index("const REWRITE_ANALYSIS"):driver.index("fn stage1_pir_build_eligible")]
program += eligible(old_driver, "baseline_input") + eligible(driver, "candidate_input")
program += """
fn check_input(command: String, backend: String) {
    let mut mask: i64 = 0
    while mask < 32 {
        let opts = CliOptions {
            backend: backend, output_ok: mask % 2 == 1,
            kir_path: if mask / 2 % 2 == 1 { "export" } else { "" },
            probe: if mask / 4 % 2 == 1 { "probe" } else { "" },
            hotpatch: mask / 8 % 2 == 1,
            cache: if mask / 16 % 2 == 1 { "1" } else { "0" },
        }
        assert_eq(baseline_input(command, opts), candidate_input(command, opts))
        mask += 1
    }
}

fn main() -> i64 {
    // Native LLVM inspection now retains verified PIR decisions. Wasm
    // inspection still follows the existing legacy output route.
    let mut inspect = CliOptions { backend: "llvm", output_ok: true, emit_llvm: true,
        kir_path: "", probe: "", hotpatch: false, cache: "0" }
    assert(!baseline_input("build", inspect))
    assert(candidate_input("build", inspect))
    inspect.target = "wasm32"
    assert(!candidate_input("build", inspect))
    let mut word: i64 = 0
    while word < 4096 {
        let mut start: i64 = 0
        while start <= 6 {
            let mut end = start
            while end <= 6 {
                let a = baseline_position("", word, start, end, 4, 12)
                let b = lex_position_after("", word, start, end, 4, 12)
                assert_eq(a.line, b.line)
                assert_eq(a.col, b.col)
                end += 1
            }
            start += 1
        }
        word += 1
    }
"""
for command in ("build","test","run","check","inspect"):
    for backend in ("llvm","direct","direct-strict"):
        program += f'    check_input("{command}", "{backend}")\n'
program += "    return 0\n}\n"
with tempfile.TemporaryDirectory() as d:
    main = Path(d)/'main.kova'
    main.write_text(program)
    exe = Path(d)/'parity'
    kova = os.environ.get('KOVA','kova')
    subprocess.run([kova,'check',str(main)],check=True)
    for mode in ([],['--release']):
        subprocess.run([kova,'build',str(main),'-o',str(exe),*mode],check=True)
        subprocess.run([str(exe)],check=True)
        print(mode or 'default', '114688 position ranges, 480 input decisions passed')
