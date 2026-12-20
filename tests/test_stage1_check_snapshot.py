"""Exercise the Stage-1 snapshot API through the shared test harness."""

import json
import os
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory


ROOT = Path(__file__).resolve().parents[1]


def snapshots(harness, entry):
    result = subprocess.run(
        [harness, "snapshot", entry], capture_output=True, encoding="utf-8",
        env={**os.environ, "KEEL_KIR_LOCS": "1", "KEEL_SOURCE_ROOT": str(ROOT)}, timeout=30,
    )
    assert result.returncode == 0, (f"{result.returncode:#x}", result.stdout, result.stderr)
    full, full_lints, check, check_lints = map(json.loads, result.stdout.splitlines())
    assert "check_only" not in full and "check_only" not in full_lints
    for snapshot in (full, full_lints, check, check_lints):
        assert snapshot["schema_version"] == 2, snapshot
        assert snapshot["files"] == full["files"] and snapshot["files"], snapshot
        assert snapshot["diagnostics"] == full["diagnostics"], snapshot
    for snapshot in (check, check_lints):
        assert snapshot["check_only"] is True, snapshot
        for field in ("symbols", "obs_anchors", "sensitive_types", "evacuate_sites", "references"):
            assert snapshot[field] == [], (field, snapshot)
        assert "body_facts_available" not in snapshot
    assert check["lints"] == [], check["lints"]
    assert all(lint in full_lints["lints"] for lint in full["lints"]), full["lints"]
    assert full_lints["lints"] == check_lints["lints"]
    return full, full_lints


def assert_syntax_clean(compiler, entry):
    result = subprocess.run(
        [compiler, "check", "--syntax-only", "--format=json", entry],
        capture_output=True, encoding="utf-8", cwd=ROOT, timeout=60,
    )
    assert result.returncode == 0, (result.stdout, result.stderr)
    snapshot = json.loads(result.stdout)["targets"][0]
    assert snapshot["diagnostics"] == [], snapshot["diagnostics"]


def assert_sync_guard_move_flow(compiler):
    entry = ROOT / "tests/stage1_conformance/v05_neg_sync_lock_guard_suspend_e0975.kova"
    expected = [number for number, line in enumerate(entry.read_text().splitlines(), 1)
                if line.endswith("// expect E0975")]
    result = subprocess.run(
        [compiler, "check", "--format=json", entry],
        capture_output=True, encoding="utf-8", cwd=ROOT, timeout=60,
    )
    assert result.returncode == 1, (result.stdout, result.stderr)
    diagnostics = json.loads(result.stdout)["targets"][0]["diagnostics"]
    errors = sorted((item["line"], item["code"]) for item in diagnostics
                    if item["severity"] == "error")
    assert errors == [(line, "E0975") for line in expected], diagnostics


def assert_check_cache_source_mutation(harness, root):
    project = root / "cache-mutation"
    project.mkdir()
    entry = project / "main.kova"
    dependency = project / "dependency.kova"
    entry.write_text("import dependency\nfn main() -> i64 { return value() }\n", encoding="utf-8")
    invalid = 'package dependency\npub fn value() -> String { return "invalid" }\n'
    dependency.write_text(invalid, encoding="utf-8")
    std = root / "distribution" / "std"
    std.mkdir(parents=True)
    cache = str(root / "cache")
    result = subprocess.run(
        [harness, "check-cache-source-mutation", entry, dependency],
        capture_output=True, encoding="utf-8", timeout=30,
        env={**os.environ, "KEEL_INSTALLED_ROOT": str(std.parent), "KOVA_STD_DIR": str(std),
             "KEEL_STD_DIR": str(std), "KOVA_CACHE_DIR": cache, "KEEL_CACHE_DIR": cache,
             "KEEL_NO_CACHE": "0", "KEEL_FRONTEND_CACHE": "1", "KEEL_DEBUG_FRONTEND": "1"},
    )
    assert result.returncode == 0, (result.returncode, result.stdout, result.stderr)
    assert "source differs from frontend fingerprint" in result.stderr, result.stderr
    assert any(item["severity"] == "error" for item in json.loads(result.stdout)["diagnostics"])
    assert dependency.read_text(encoding="utf-8") == invalid


def assert_const_continuations(compiler, harness, root):
    cases = [
        ("1 + 2 * 3 - 4 / 2 % 2", "7"),
        ("1 << 3 >> 1 | 2 ^ 3 & 1", "7"),
        ("1 < 2 && 2 <= 2 && 3 > 2 && 3 >= 3", "true"),
        ("1 == 1 && 2 != 3 || false", "true"),
        ("false && (1 / 0 == 0)", "false"),
        ("true || (1 / 0 == 0)", "true"),
        ('"hello" + " world"', '"hello world"'),
        ("40 + -2", "38"),
    ]
    operators = {"+", "-", "*", "/", "%", "<<", ">>", "|", "^", "&",
                 "<", "<=", ">", ">=", "==", "!=", "&&", "||"}
    entry = root / "const_continuations.kova"
    for multiline in (False, True):
        declarations, checks = [], []
        for index, (expression, expected) in enumerate(cases):
            if multiline:
                # Comments and blank lines do not change the last effective token.
                expression = " ".join(
                    token + " // continued\n\n    " if token in operators else token
                    for token in expression.split(" ")
                )
            declarations.append(f"const VALUE_{index} = {expression}\n")
            checks.append(f"    if VALUE_{index} != {expected} {{ return {index + 1} }}\n")
        # Adjacent declarations must still end at ordinary newlines and semicolons.
        declarations.append("const LAST = 42; const AFTER = 43\n")
        checks.append("    if LAST != 42 || AFTER != 43 { return 99 }\n")
        entry.write_text("".join(declarations) + "\nfn main() -> i64 {\n" +
                         "".join(checks) + "    return 0\n}\n", newline="\n")
        assert_syntax_clean(compiler, entry)
        full, _ = snapshots(harness, entry)
        assert not full["diagnostics"], (multiline, full["diagnostics"])
        result = subprocess.run(
            [compiler, "run", entry], capture_output=True, encoding="utf-8",
            cwd=ROOT, timeout=60,
        )
        assert result.returncode == 0, (multiline, result.stdout, result.stderr)


def main():
    compiler = Path(sys.argv[1]).resolve()
    harness = Path(sys.argv[2]).resolve()
    assert_sync_guard_move_flow(compiler)
    with TemporaryDirectory() as directory:
        root = Path(directory)
        assert_check_cache_source_mutation(harness, root)
        assert_syntax_clean(compiler, ROOT / "std/mem/mem.kova")
        arrays = root / "repeated_arrays.kova"
        arrays.write_text("""struct Claim { value: i64 }
fn scoped(callback: fn(mut Claim, mut Claim) -> i64) -> void {}
fn main() {
    let claims = [Claim { value: 0 }; 32]
    let empty: [0]i64 = [0; 0]
    let values = [1, 2, 3]
    let triple: (i64, i64, i64) = (1, 2, 3)
    while let Some(item) = next_value() { consume(item) }
    update(mut claims[0].value)
}
""", encoding="utf-8")
        assert_syntax_clean(compiler, arrays)
        pointer_types = root / "pointer_types.kova"
        pointer_types.write_text('''fn probe() -> void {
    let _ = cast[*const T](value)
    let _ = cast[*mut T](value)
}
''', newline="\n")
        assert_syntax_clean(compiler, pointer_types)
        assert_const_continuations(compiler, harness, root)

        entry = root / "example.kova"
        program = '''package example
import helper.{value}

fn unused() -> i64 { return 0 }
fn main() -> i64 {
    let mut result = value() + value()
    return result
}
'''
        entry.write_text(program, newline="\n")
        # A different file has a referenced declaration at the same byte offset.
        unused_offset = program.index("unused")
        helper_prefix = "package helper\n"
        padding = "\n" * (unused_offset - len(helper_prefix) - len("pub fn "))
        (root / "helper.kova").write_text(
            helper_prefix + padding + "pub fn value() -> i64 { return 1 }\n", newline="\n",
        )
        full, full_lints = snapshots(harness, entry)
        assert {file["path"] for file in full["files"]} == {"example.kova", "helper.kova"}
        assert not full["diagnostics"], full["diagnostics"]
        for snapshot in (full, full_lints):
            assert snapshot["symbols"] and snapshot["references"], snapshot
            assert snapshot["body_facts_available"] is True, snapshot
            refs = snapshot["references"]
            assert len({(ref["file"], ref["offset"], ref["name"]) for ref in refs}) == len(refs)
            assert sum(ref["target_file"] == "helper.kova" and ref["target_offset"] == unused_offset
                       for ref in refs) == 2
            assert sum(symbol["kind"] == "local" and symbol["name"] == "result"
                       for symbol in snapshot["symbols"]) == 1
        assert {lint["rule"] for lint in full_lints["lints"]} == {"dead_code", "unused_mut"}
        dead_code, = (lint for lint in full_lints["lints"] if lint["rule"] == "dead_code")
        assert (dead_code["file"], dead_code["offset"]) == ("example.kova", unused_offset), dead_code

        entry.write_text('''import std.err.{ErrorManager, TrapInfo, TrapDecision}

struct Recovery {}
impl ErrorManager for Recovery {
    @no_suspend
    pub fn decide(self, _info: TrapInfo, _holding_shared_lock: bool) -> TrapDecision {
        return TrapDecision.IsolateTask
    }
}
''', newline="\n")
        full, _ = snapshots(harness, entry)
        assert {diagnostic["code"] for diagnostic in full["diagnostics"]} == {"E1902"}, full["diagnostics"]


if __name__ == "__main__":
    main()
