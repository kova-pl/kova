"""Exercise the DWARF suite through kova, LLVM IR, timings, and Mach-O objects.

Run as test_dwarf_debug.py <kova> [--llvm-opt <opt>]. The CLI exposes the
deserializer's file mapping through emitted IR, with no direct access to its
in-memory table. The relocated fixture preserves the source layout under a
different project root.
"""

import argparse
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory


ENTRY_RECORD = '; @file 1 "@project/entry.kova"'
FILE_RECORD = '; @file 0 "@project/src/alpha.kova"'
HELPERS = 18


def write_fixture(root):
    lines = []

    def at(line, *statements):
        lines.extend([""] * (line - 1 - len(lines)))
        lines.extend(statements)

    for index in range(HELPERS):
        at(10 + 4 * index, f"fn h{index}(x: i64) -> i64 {{", "",
           f"    let v{index} = x + {index + 1}", f"    return v{index} }}")
    at(90, "fn add(a: i64, b: i64) -> i64 {", "", "    let sum = a + b", "    return sum", "}")
    at(100, "fn main() -> i64 {", "", "    let a = add(20, 21)", "    print_i64(a)",
       "    let b = h17(1)", "    print_i64(b)", "    return 0", "}")
    source = root / "src" / "alpha.kova"
    source.parent.mkdir(parents=True)
    source.write_text("\n".join(lines) + "\n", encoding="utf-8")
    (root / "mod.kova").write_text('Mod { name: "dwarf_fixture", }\n', encoding="utf-8")
    entry = root / "entry.kova"
    entry.parent.mkdir(parents=True, exist_ok=True)
    entry.write_text("import alpha\n", encoding="utf-8")
    return entry


def run(args, work, env, *, merge_output=False):
    command = [str(arg) for arg in args]
    result = subprocess.run(
        command, cwd=work, env=env, stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT if merge_output else subprocess.PIPE, timeout=120,
    )
    assert result.returncode == 0, (
        f"{command} exited {result.returncode}\n"
        f"{result.stdout.decode(errors='replace')}{(result.stderr or b'').decode(errors='replace')}"
    )
    return result


def emit_verified_ir(compiler, entry, work, env, llvm_opt, name, opt_level, locations):
    kir_path = work / f"{name}.kir"
    executable = work / f"{name}.exe"
    # --verify-llvm reaches codegen through build. Use one module as in the
    # original IR tests. An external opt can verify the actual emitted text.
    result = run([compiler, "build", entry, "--emit-llvm", "--verify-llvm",
                  f"--opt={opt_level}", f"--emit-cbpir={kir_path}", "-o", executable],
                 work, {**env, "KEEL_KIR_LOCS": locations, "KEEL_CGU_COUNT": "1"})
    if llvm_opt:
        ir_path = work / f"{name}.ll"
        ir_path.write_bytes(result.stdout)
        verified = run([llvm_opt, "-passes=verify", "-disable-output", ir_path], work, env)
        assert not verified.stderr, (name, verified.stderr)
    return result.stdout.decode().replace("\r\n", "\n"), kir_path.read_text(encoding="utf-8")


def test_llvm_metadata(compiler, entry, work, env, llvm_opt):
    ir, kir = emit_verified_ir(compiler, entry, work, env, llvm_opt, "debug", 0, "1")
    assert re.findall(r"^; @file .+$", kir, re.MULTILINE) == [ENTRY_RECORD, FILE_RECORD], kir

    assert "; @loc 1 1 1" in kir.splitlines(), "KIR lacks the entry source anchor"

    unit = re.search(r"(?m)^(!\d+) = distinct !DICompileUnit\([^\n]*\bfile: (!\d+),", ir)
    assert unit, "Debug IR lacks a DICompileUnit with a file"
    unit_id, file_id = unit.groups()
    assert f"!llvm.dbg.cu = !{{{unit_id}}}" in ir, "DICompileUnit is not registered"
    assert re.search(rf'(?m)^{file_id} = !DIFile\(filename: "src/alpha\.kova", directory: "\."\)', ir), (
        "Debug IR does not preserve the KIR file in the compile unit's DIFile"
    )
    flag = re.search(r'(?m)^(!\d+) = !\{i32 \d+, !"Dwarf Version", i32 5\}$', ir)
    flags = re.search(r"(?m)^!llvm\.module\.flags = !\{([^\n]*)\}$", ir)
    assert flag and flags and flag[1] in flags[1].split(", "), "Debug IR does not declare DWARF 5"

    subprograms = {
        name: (node, file, unit)
        for node, name, file, unit in re.findall(
            r'(?m)^(!\d+) = distinct !DISubprogram\(name: "([^"]+)"[^\n]*'
            r'\bfile: (!\d+),[^\n]*\bunit: (!\d+)\)', ir,
        )
    }
    bodies = dict(re.findall(r"^define [^\n]* !dbg (!\d+) \{\n(.*?)^\}", ir, re.M | re.S))
    for name in [*(f"h{i}" for i in range(HELPERS)), "add", "main"]:
        assert name in subprograms, f"Debug IR lacks a DISubprogram for {name}"
        node, file, cu = subprograms[name]
        assert (file, cu) == (file_id, unit_id) and node in bodies, (
            f"DISubprogram for {name} is not attached to the definition and source file"
        )
    for name, line in [("h0", 12), ("add", 92), ("main", 102)]:
        assert f"; @loc 0 {line} 5" in kir.splitlines(), f"KIR lacks the statement location at {line}"
        scope = subprograms[name][0]
        locations = re.findall(rf"(?m)^(!\d+) = !DILocation\(line: {line}, .*scope: {scope}\)", ir)
        assert set(locations).intersection(re.findall(r"!dbg (!\d+)\b", bodies[scope])), (
            f"{name} has no instruction with a DILocation for KIR line {line}"
        )

    ir, plain_kir = emit_verified_ir(compiler, entry, work, env, llvm_opt, "synthetic", 0, "0")
    assert not re.search(r"(?m)^; @(?:file|loc)\b", plain_kir), "Synthetic fixture has source comments"
    assert re.sub(r"(?m)^; @(?:file|loc) .+\n", "", kir) == plain_kir, "Synthetic fixture changed the KIR program"
    assert "!DICompileUnit(" in ir and '!DISubprogram(name: "main"' in ir, (
        "Debug IR without KIR locations lacks synthetic compile unit or main subprogram"
    )
    ir, release_kir = emit_verified_ir(compiler, entry, work, env, llvm_opt, "release", 3, "1")
    assert release_kir == kir, "Release and Debug checks consumed different KIR"
    assert "!DICompileUnit(" not in ir and "Dwarf Version" not in ir, "Release IR contains DWARF metadata"


def build(compiler, entry, executable, work, env, *options):
    output = run([compiler, "build", entry, "-o", executable, "--opt=0", "--verify-llvm",
                  "--timings", "--format=json", *options], work, env).stdout
    for line in output.splitlines():
        data = json.loads(line)
        if "cgu_total" in data:
            counts = tuple(data.get(key) for key in ("cgu_total", "cgu_hits", "cgu_misses"))
            assert all(type(count) is int and count >= 0 for count in counts), data
            return counts
    raise AssertionError(f"Missing backend CGU timings for {executable}: {output!r}")


def check_output(executable, work, env):
    output = run([executable], work, env, merge_output=True).stdout
    assert output.replace(b"\r\n", b"\n") == b"41\n19\n", (executable, output)


def debug_map_objects(executable, work, env):
    objects = []
    for line in run(["nm", "-ap", executable], work, env).stdout.decode().splitlines():
        fields = line.split(maxsplit=5)
        if len(fields) == 6 and fields[4] == "OSO":
            objects.append(work / fields[5].rstrip())
    assert objects, f"{executable} lacks Mach-O N_OSO debug map entries"
    for obj in objects:
        assert obj.is_file(), f"{executable} references missing object {obj}"
    return objects


def check_dwarf_section(obj, work, env):
    sections = run(["otool", "-l", obj], work, env).stdout.decode()
    assert re.search(r"(?m)^\s*sectname __debug_info\s*\n\s*segname __DWARF\s*$", sections), (
        f"{obj} lacks a __DWARF,__debug_info section"
    )


def test_single_object_debug(compiler, entry, work, env):
    executable = work / "dwarf-single.exe"
    obj = work / "dwarf-single.o"
    total, _, _ = build(compiler, entry, executable, work, env, f"--keep-obj={obj}")
    assert total == 0, f"Single-object build reported {total} CGUs"
    assert obj.is_file(), f"Debug build did not retain {obj}"
    check_output(executable, work, env)
    if sys.platform == "darwin":
        objects = debug_map_objects(executable, work, env)
        assert obj in objects, f"Debug map does not reference retained object {obj}: {objects}"
        check_dwarf_section(obj, work, env)


def test_sharded_debug(compiler, entry, work, env, cache):
    executable = work / "dwarf-sharded.exe"
    kir_path = work / "sharded.kir"
    total, hits, misses = build(compiler, entry, executable, work, env, f"--emit-cbpir={kir_path}")
    assert total >= 2 and hits == 0 and misses == total, ("cold CGUs", total, hits, misses)
    check_output(executable, work, env)
    original_kir = kir_path.read_text(encoding="utf-8")
    assert re.findall(r"^; @file .+$", original_kir, re.MULTILINE) == [ENTRY_RECORD, FILE_RECORD], original_kir

    warm = build(compiler, entry, executable, work, env, f"--emit-cbpir={kir_path}")
    assert kir_path.read_text(encoding="utf-8") == original_kir, "Warm build changed the KIR"
    assert warm == (total, total, 0), ("warm CGUs", warm, total)

    relocated = write_fixture(work / "other-workspace")
    moved_exe = work / "dwarf-sharded-relocated.exe"
    moved_kir_path = work / "relocated.kir"
    moved = build(compiler, relocated, moved_exe, work, env, f"--emit-cbpir={moved_kir_path}")
    moved_kir = moved_kir_path.read_text(encoding="utf-8")
    assert moved_kir == original_kir, "Relocation changed the KIR source records"
    assert moved == (total, total, 0), ("relocated CGUs", moved, total)

    if sys.platform == "darwin":
        objects = set(debug_map_objects(executable, work, env))
        assert len(objects) >= 2, f"Sharded debug map lacks distinct CGU objects: {objects}"
        for obj in objects:
            assert obj.suffix == ".o" and cache in obj.resolve().parents, f"Object is outside CGU cache: {obj}"
            check_dwarf_section(obj, work, env)
        moved_objects = set(debug_map_objects(moved_exe, work, env))
        assert moved_objects == objects, ("relocated debug map objects", moved_objects, objects)




def write_debugloc_restore_fixture(root):
    lines = []

    def at(line, *statements):
        lines.extend([""] * (line - 1 - len(lines)))
        lines.extend(statements)

    at(10, "fn id(v: i64) -> i64 {", "    return v", "}")
    at(15, "fn combine(a: i64, b: i64) -> i64 {", "    return a + b", "}")
    at(25, "fn parent_subexpr(x: i64) -> i64 {",
       "    let res = combine(",
       "        id(x),",
       "        2,",
       "    )",
       "    return res",
       "}")
    at(40, "fn cleanup_return(x: i64) -> i64 {",
       "    let mut acc: i64 = x",
       "    defer {",
       "        acc = id(acc)",
       "    }",
       "    return acc + 1",
       "}")
    at(55, "fn main() -> i64 {",
       "    let a = parent_subexpr(20)",
       "    let b = cleanup_return(a)",
       "    print_i64(b)",
       "    return 0",
       "}")
    source = root / "src" / "restore.kova"
    source.parent.mkdir(parents=True)
    source.write_text("\n".join(lines) + "\n", encoding="utf-8")
    (root / "mod.kova").write_text('Mod { name: "dwarf_restore_fixture", }\n', encoding="utf-8")
    entry = root / "entry.kova"
    entry.write_text("import restore\n", encoding="utf-8")
    return entry


def test_dwarf_debugloc_restoration(compiler, work, env, llvm_opt):
    entry = write_debugloc_restore_fixture(work / "restore-proj")
    ir, _kir = emit_verified_ir(compiler, entry, work, env, llvm_opt, "restore", 0, "1")

    subprograms = {
        name: node
        for node, name in re.findall(
            r'(?m)^(!\d+) = distinct !DISubprogram\(name: "([^"]+)"', ir,
        )
    }
    bodies = dict(re.findall(r"^define [^\n]* !dbg (!\d+) \{\n(.*?)^\}", ir, re.M | re.S))
    loc_lines = {
        node: int(line)
        for node, line in re.findall(r"(?m)^(!\d+) = !DILocation\(line: (\d+),", ir)
    }

    assert "parent_subexpr" in subprograms and subprograms["parent_subexpr"] in bodies, (
        "Debug IR lacks parent_subexpr definition"
    )
    parent_body = bodies[subprograms["parent_subexpr"]]
    combine_calls = re.findall(r"call [^\n]*@[^\n]*combine\([^\n]*!dbg (!\d+)", parent_body)
    assert combine_calls, f"parent_subexpr IR lacks call to combine with !dbg:\n{parent_body}"
    combine_lines = [loc_lines[m] for m in combine_calls if m in loc_lines]
    assert 26 in combine_lines and 27 not in combine_lines, (
        f"parent call combine() must keep line 26 after sub-expression id(x) on line 27, got {combine_lines}"
    )

    assert "cleanup_return" in subprograms and subprograms["cleanup_return"] in bodies, (
        "Debug IR lacks cleanup_return definition"
    )
    cleanup_body = bodies[subprograms["cleanup_return"]]
    ret_dbgs = re.findall(r"^\s*ret [^\n]*!dbg (!\d+)", cleanup_body, re.M)
    assert ret_dbgs, f"cleanup_return IR lacks ret with !dbg:\n{cleanup_body}"
    ret_lines = [loc_lines[m] for m in ret_dbgs if m in loc_lines]
    assert 45 in ret_lines and 43 not in ret_lines, (
        f"return after defer cleanup block must keep line 45 (not defer line 43), got {ret_lines}"
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("compiler", type=Path)
    parser.add_argument("--llvm-opt", type=Path)
    args = parser.parse_args()
    compiler = args.compiler.resolve()
    llvm_opt = args.llvm_opt or shutil.which("opt-23") or shutil.which("opt")
    if llvm_opt:
        llvm_opt = Path(llvm_opt).resolve()
    else:
        print("LLVM opt is unavailable for printed IR verification. Build codegen uses --verify-llvm.")
    if sys.platform != "darwin":
        print("Skipping Mach-O N_OSO and __DWARF assertions outside macOS.")
    with TemporaryDirectory(prefix="keel-dwarf-debug-") as directory:
        work = Path(directory).resolve()
        cache = work / "cgu-cache"
        env = {
            **os.environ,
            "TMPDIR": str(work), "TMP": str(work), "TEMP": str(work),
            "KOVA_CACHE_DIR": str(cache), "KEEL_CACHE_DIR": str(cache), "KEEL_GLOBAL_CACHE_DIR": str(cache),
            "KEEL_LOCAL_CACHE_DIR": str(work / "local-cache"),
            "KEEL_FRONTEND_CACHE": "0", "KEEL_CGU_CACHE": "1", "KEEL_CGU_COUNT": "4",
            "KEEL_KIR_LOCS": "1",
        }
        entry = write_fixture(work / "original")
        test_llvm_metadata(compiler, entry, work, env, llvm_opt)
        test_single_object_debug(compiler, entry, work, env)
        test_sharded_debug(compiler, entry, work, env, cache)
        test_dwarf_debugloc_restoration(compiler, work, env, llvm_opt)


if __name__ == "__main__":
    main()
