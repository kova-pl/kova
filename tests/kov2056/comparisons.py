"""KOV-2056. Consumer fixture and resolved CBPIR checks for 229/230."""
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path.insert(0, str(ROOT / "tests/cli"))
from test_r35_wrapping_builtin import _parse_cbpir

ENV = dict(os.environ, KOVA_SOURCE_ROOT=str(ROOT), KEEL_SOURCE_ROOT=str(ROOT),
           KOVA_STD_DIR=str(ROOT / "std"), KEEL_STD_DIR=str(ROOT / "std"),
           KEEL_FRONTEND_CACHE="0")
CALL_RESOLVED = 26
NOT = 41


def inspect_pir(blob):
    ir = _parse_cbpir(blob)
    funcs = ir["funcs"]
    # The fixture has unique function names in declaration table order.
    names = list(funcs)

    def instructions(fn):
        for inst in fn["insts"]:
            if inst["opcode"] not in (CALL_RESOLVED, NOT):
                continue
            assert inst["span_id"] < fn["spans_len"], inst
            span = ir["spans"][fn["spans_start"] + inst["span_id"]]
            yield span["line"], inst

    source = (HERE / "operators.kova").read_text(encoding="utf8").splitlines()
    lines = [i for i, line in enumerate(source, 1) if "operand(mut trace," in line]
    assert len(lines) == 6
    body = list(instructions(funcs["exercise"]))
    for line, method in zip(lines, ["eq"] * 2 + ["partial_cmp"] * 4):
        calls = [i for origin, i in body if origin == line and i["opcode"] == CALL_RESOLVED]
        targets = [names[i["op2"]] for i in calls]
        assert targets == ["operand", "operand", "User." + method], (line, targets)
        assert calls[-1]["op1"] == 2
        if method == "eq" and "!=" in source[line - 1]:
            assert any(origin == line and i["opcode"] == NOT and i["op0"] == calls[-1]["result_id"]
                       for origin, i in body), body
    for generic, target in (("equal", "User.eq"), ("before", "User.partial_cmp")):
        [specialization] = [f for name, f in funcs.items() if name.startswith(generic + "$m$")]
        assert [names[i["op2"]] for _, i in instructions(specialization)
                if i["opcode"] == CALL_RESOLVED] == [target]


def negatives():
    bare = "struct Bare { id: i64 }\n"
    enum = "enum State { A, B }\n"
    yield enum + "fn bad(a: State, b: State) -> bool { return a == b }", "PartialEq"
    custom = enum + "impl PartialEq for State { @no_suspend pub fn eq(self, other: State) -> bool { return true } }\n"
    for ty in ("(State, i64)", "[2]State", "Option[[2]State]"):
        yield custom + f"fn bad(a: {ty}, b: {ty}) -> bool {{ return a != b }}", "PartialEq"
    for op in ("==", "!=", "<", "<=", ">", ">="):
        trait = "PartialEq" if op in ("==", "!=") else "PartialOrd"
        yield bare + f"fn bad(a: Bare, b: Bare) -> bool {{ return a {op} b }}", trait
        yield f"fn bad[T](a: T, b: T) -> bool {{ return a {op} b }}", trait
    yield bare + """impl Bare { pub fn eq(self, other: Bare) -> bool { return true } }
fn bad(a: Bare, b: Bare) -> bool { return a == b }""", "PartialEq"
    yield bare + "fn bad(a: Option[Bare], b: Option[Bare]) -> bool { return a == b }", "PartialEq"
    yield "fn bad[T: PartialEq](a: T, b: T) -> bool { return a < b }", "PartialOrd"
    yield "fn bad(a: dyn PartialEq, b: dyn PartialEq) -> bool { return a == b }", "E0724"
    yield "fn bad(a: dyn PartialOrd, b: dyn PartialOrd) -> bool { return a >= b }", "E0724"
    for rhs in ("u32", "i64", "f64"):
        yield f"fn bad(a: i32, b: {rhs}) -> bool {{ return a == b }}", "E0202"
    impl = "impl PartialEq for Bare { @no_suspend pub fn eq(self, other: Bare) -> bool { return true } }\n"
    yield bare + impl * 2 + "fn bad(a: Bare, b: Bare) -> bool { return a != b }", "E0721"


def main(exe, mode):
    with tempfile.TemporaryDirectory(prefix="kov2056-") as tmp:
        root = Path(tmp)
        (root / "mod.kova").write_text('Mod { name: "compare", allow_experimental: ["std.testing"] }\n', encoding="utf8")
        src = root / "main.kova"

        def invoke(command, *args, error=None):
            result = subprocess.run([exe, command, src, *args], cwd=root, env=ENV,
                                    capture_output=True, text=True, timeout=120)
            log = result.stdout + result.stderr
            if error:
                assert result.returncode == 1 and error in log, (src.read_text(), log[:2000])
            else:
                assert result.returncode == 0, log[:2000]
            if error == "PartialEq" and "fn bad(a: State," in src.read_text():
                assert "type declared at " in log, log
            if error == "E0721":
                assert "candidates at " in log and " and " in log, log
            return result.stdout

        shutil.copytree(HERE / "provider", root / "provider")
        inner = "Bare" if mode == "reject" else "User"
        src.write_text(f"""package main
import std.cmp.{{PartialEq}}
import provider.{{{inner}}}
struct Wrapper[T] {{ value: T }}
impl[T: PartialEq] PartialEq for Wrapper[T] {{
    @no_suspend
    pub fn eq(self, other: Wrapper[T]) -> bool {{ return self.value == other.value }}
}}
fn same[T: PartialEq](a: T, b: T) -> bool {{ return a == b }}
fn compare(a: Wrapper[{inner}], b: Wrapper[{inner}]) -> bool {{ return same(a, b) }}
fn main() {{}}
""", encoding="utf8")
        invoke("check", error="PartialEq" if mode == "reject" else None)

        if mode == "reject":
            # Option and Result now delegate equality to the payload impl.
            # Distinct tags compare equal only if State.eq is actually used.
            src.write_text("""package main
import std.cmp.{PartialEq}
enum State { A, B }
impl PartialEq for State { @no_suspend pub fn eq(self, other: State) -> bool { return true } }
fn main() {
    let a: Option[State] = Some(State.A)
    let b: Option[State] = Some(State.B)
    let x: Result[i64, State] = Err(State.A)
    let y: Result[i64, State] = Err(State.B)
    assert(!(a != b))
    assert(!(x != y))
    assert(a != None)
    assert(x != Ok(1))
}
""", encoding="utf8")
            invoke("run", "--opt=0")
            for case, diagnostic in negatives():
                src.write_text("package main\nimport std.cmp.{PartialEq, PartialOrd, Ordering}\n"
                               + case + "\nfn main() {}\n", encoding="utf8")
                invoke("check", error=diagnostic)
        else:
            assert mode == "dispatch"
            src.write_text("""package main
import std.cli
import std.http
import std.sync.broadcast
import std.testing.{assert_ne}
import std.derive
fn main() { assert_ne(1i64, 2i64) }
""", encoding="utf8")
            invoke("check")
            for op in ("==", "!="):
                src.write_text(f"""package main
@ensures(result >= 0 && result == n)
fn checked(n: u64) -> u64 {{ return n }}
fn same(a: String, b: String) -> bool {{ return a {op} b }}
fn main() {{ let _ = same("a", "b") }}
""", encoding="utf8")
                invoke("check", "--emit-cbpir=eq.pir", "--opt=0")
                funcs = _parse_cbpir((root / "eq.pir").read_bytes())["funcs"]
                body = funcs["same"]["insts"]
                [call] = [i for i in body if i["opcode"] == CALL_RESOLVED]
                assert list(funcs)[call["op2"]].endswith("String.eq"), funcs.keys()
                assert sum(i["opcode"] == NOT for i in body) == (op == "!=")
            src.write_text("""package main
fn main() {
    let left = "abc"
    let right = "abd"
    assert(left < right)
    assert(right >= left)
    assert(false < true)
    assert(!(true <= false))
}
""", encoding="utf8")
            invoke("run", "--opt=0")
            shutil.copyfile(HERE / "drop.kova", src)
            trace = invoke("run", "--opt=0").split()
            assert trace == ("make make eq right left after make fail early "
                             "make make eq temp kept done kept").split(), trace
            shutil.copyfile(HERE / "operators.kova", src)
            invoke("check", "--emit-cbpir=ops.pir", "--opt=0")
            inspect_pir((root / "ops.pir").read_bytes())
            trace = invoke("run", "--opt=0").split()
            assert trace == ["eq"] * 2 + ["partial_cmp"] * 4 + ["eq"] + ["partial_cmp"] * 9, trace
    print("PASS KOV-2056", mode)


if __name__ == "__main__":
    main(Path(sys.argv[1]).resolve(), sys.argv[2])
