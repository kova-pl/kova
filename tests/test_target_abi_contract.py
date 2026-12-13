"""Check the C declaration, call, and export ABI with linker-free LLVM emission."""

from pathlib import Path
import re
import subprocess
import sys


ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "tests/stage1_conformance/abi_contract_records.kova"
TARGETS = {
    "x86_64-unknown-linux-gnu": "sysv",
    "x86_64-unknown-linux-musl": "sysv",
    "aarch64-apple-darwin": "darwin",
    "aarch64-unknown-linux-gnu": "aapcs",
    "aarch64-unknown-linux-musl": "aapcs",
    "x86_64-pc-windows-msvc": "win64",
    "wasm32-unknown-unknown": "wasm",
    "wasm32-wasip2": "wasm",
}

# Each entry gives the complete result type and parameter list, including the
# position of the hidden result pointer and the LLVM parameter attributes.
RECORDS = {
    "r8": ("Contract8", 4),
    "r12": ("Contract12", 4),
    "r16": ("Contract16", 8),
    "r24": ("Contract24", 8),
    "r3": ("Contract3", 1),
    "nested": ("ContractNested", 8),
    "padded": ("ContractPadded", 8),
    "single": ("ContractDouble", 8),
    "hfa": ("ContractHfa", 8),
}
MIXED = ("ptr", "ptr", "i32", "i32", "i64", "double", "i64")


def byval(record, align):
    return f"ptr byval(%struct.{record}) align {align}"


def indirect(case, family, *scalars):
    record, align = RECORDS[case]
    result = f"ptr sret(%struct.{record}) align {align}"
    argument = byval(record, max(8, align)) if family == "sysv" else (
        byval(record, align) if family == "wasm" else "ptr"
    )
    return "void", (result, *scalars, argument)


def contracts(family):
    if family == "sysv":
        shapes = {
            "r8": ("i64", ("i64",)),
            "r12": ("{ i64, i32 }", ("i64", "i32")),
            "r16": ("{ i64, i64 }", ("i64", "i64")),
            "r24": indirect("r24", family),
            "r3": ("i24", ("i24",)),
            "nested": indirect("nested", family),
            "padded": ("{ i8, double }", ("i8", "double")),
            "single": ("double", ("double",)),
            "hfa": indirect("hfa", family),
            "mixed": ("{ i64, i64 }", (*MIXED, byval("Contract16", 8))),
        }
    elif family in {"darwin", "aapcs"}:
        pair = "[2 x i64]"
        shapes = {
            "r8": ("i64", ("i64",)),
            "r12": (pair, (pair,)),
            "r16": (pair, (pair,)),
            "r24": indirect("r24", family),
            "r3": ("i24", ("i64",)),
            "nested": indirect("nested", family),
            "padded": (pair, (pair,)),
            "single": ("%struct.ContractDouble", ("[1 x double]",)),
            "hfa": ("%struct.ContractHfa", ("[3 x double]",)),
            "mixed": (pair, (*MIXED, pair)),
        }
    else:
        shapes = {case: indirect(case, family) for case in RECORDS}
        if family == "win64":
            shapes["r8"] = ("i64", ("i64",))
            shapes["single"] = ("i64", ("i64",))
        else:
            shapes["single"] = ("double", ("double",))
        shapes["mixed"] = indirect("r16", family, *MIXED)

    if family == "aapcs":
        shapes["narrow"] = ("i1", ("i8", "i16", "i1"))
    elif family == "win64":
        shapes["narrow"] = ("zeroext i1", ("i8", "i16", "i1 zeroext"))
    else:
        shapes["narrow"] = ("zeroext i1", ("i8 signext", "i16 zeroext", "i1 zeroext"))
    return shapes


def require_line(lines, pattern, label):
    matches = [line for line in lines if re.fullmatch(pattern, line)]
    if len(matches) != 1:
        raise AssertionError(f"{label}\nExpected exactly one /{pattern}/\n" + "\n".join(lines))
    return matches[0]


def check_win64_callbacks(ir):
    # The read callback reproduces the shifted output pointer on Win64.
    cases = [
        ("i32", ("i64", "ptr", "i64", "i64", "i64"), {1: "Contract16"}),
        ("void", ("ptr sret(%struct.Contract24) align 8", "ptr", "i64", "ptr"),
         {1: "Contract24", 3: "Contract3"}),
        ("i64", ("i8", "i16", "i32", "i64"), {}),
    ]
    for result, args, copies in cases:
        params = ", ".join(re.escape(t) + (" %result" if "sret" in t else f" %arg{i}")
                           for i, t in enumerate(args))
        entry = re.search(rf'^define internal {result} (@[^ (]+)\({params}\).*?^}}',
                          ir, re.MULTILINE | re.DOTALL)
        assert entry, params
        assert f"store ptr {entry[1]}," in ir, entry[1]
        operands = ", ".join(re.escape(t) + r" (%v\d+)" for t in args)
        call = re.search(rf"call {result} %v\d+\({operands}\)", ir)
        assert call, operands
        for index, record in copies.items():
            slot = call[index + 1]
            assert f"{slot} = alloca %struct.{record}, align 16" in ir, slot
            assert re.search(rf"store %struct\.{record} %v\d+, ptr {slot}, align 16", ir), slot
            assert f"load %struct.{record}, ptr %arg{index}," in entry[0], entry[0]
        if result == "void":
            assert re.search(r"store %struct\.Contract24 %v\d+, ptr %result,", entry[0])
            assert f"load %struct.Contract24, ptr {call[1]}," in ir


def check_contract(ir, triple, family):
    # LLVM's printer elides optional identifier quotes. A compiler built
    # without a foreign LLVM target machine emits the lowering's original text.
    ir = re.sub(r'([%@])"([\w.]+)"', r"\1\2", ir)
    if family == "win64":
        check_win64_callbacks(ir)
    triple_pattern = {
        "aarch64-apple-darwin": r'(?:aarch64|arm64)-apple-darwin',
        "wasm32-wasip2": r'wasm32-(?:unknown-)?wasip2',
    }.get(triple, re.escape(triple))
    lines = ir.splitlines()
    require_line([line for line in lines if line.startswith("target triple")],
                 r'target triple = "' + triple_pattern + '"', triple)
    mangling = {"darwin": "o", "win64": "w"}.get(family, "e")
    require_line([line for line in lines if line.startswith("target datalayout")],
                 rf'target datalayout = "e-m:{mangling}-[\w:.-]+"', triple)
    value = r" %(?:v\d+|arg\d+|result)"
    for case, (result, args) in contracts(family).items():
        related = [line for line in lines
                   if f"@import_{case}(" in line or f"@export_{case}(" in line]
        types = ", ".join(map(re.escape, args))
        parameters = ", ".join(re.escape(ty) + value for ty in args)
        result_type = re.escape(result)
        label = f"{triple} / {case}"
        require_line(related, rf"declare {result_type} @import_{case}\({types}\)(?: #\d+)?", label)
        call = require_line(
            related,
            rf"  (?:%v\d+ = )?call {result_type} @import_{case}\({parameters}\)(?:, !dbg !\d+)?",
            label,
        )
        linkage = "dllexport " if family == "win64" else ""
        exported = require_line(
            related,
            rf"define {linkage}{result_type} @export_{case}\({parameters}\) (?:#[0-9]+|nounwind) {{",
            label,
        )
        if family == "wasm":
            attr = re.search(r"#(\d+) \{$", exported)
            assert attr and re.search(
                rf'^attributes #{attr[1]} = {{.*"wasm-export-name"="export_{case}".*}}$',
                ir, re.MULTILINE,
            ), label
        if family == "win64" and args[0].startswith("ptr sret("):
            # The last argument points to an aligned, populated caller copy.
            record = "Contract16" if case == "mixed" else RECORDS[case][0]
            slot = re.search(r", ptr (%v\d+)\)", call)[1]
            assert f"{slot} = alloca %struct.{record}, align 16" in ir, label
            assert re.search(rf"store %struct\.{record} %v\d+, ptr {re.escape(slot)}, align 16", ir), label


def main():
    compiler = Path(sys.argv[1]).resolve()
    for triple, family in TARGETS.items():
        completed = subprocess.run(
            [compiler, "check", FIXTURE, "--emit-llvm", "--opt=0", f"--target={triple}"],
            cwd=ROOT, capture_output=True, text=True, encoding="utf-8", timeout=15,
        )
        if completed.returncode:
            raise AssertionError(f"{triple}: {completed.stderr}\n{completed.stdout}")
        check_contract(completed.stdout, triple, family)
    print(f"C ABI contracts passed for {len(TARGETS)} triples")


if __name__ == "__main__":
    main()
