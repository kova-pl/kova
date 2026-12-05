"""Exercise the Stage-1 snapshot ABI with a local build's keelc and linker inputs."""

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory


ROOT = Path(__file__).resolve().parents[1]
HARNESS = '''
extern "c" fn keel_host_analyze_with_stage1_json(entry: String, overlay: i64, flags: i64) -> String

fn main() -> i64 {
    unsafe { keel_host_register_stage1_analyzer(0) }
    let entry = unsafe { keel_argv(1) }
    let mut flags = 0
    while flags < 4 {
        println(unsafe { keel_host_analyze_with_stage1_json(entry, 0, flags) })
        flags += 1
    }
    return 0
}
'''


def snapshots(harness, entry):
    result = subprocess.run(
        [harness, entry], capture_output=True, text=True,
        env={**os.environ, "KEEL_KIR_LOCS": "1"}, timeout=30,
    )
    assert result.returncode == 0, (result.stdout, result.stderr)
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
    assert full["lints"] == check["lints"] == []
    assert full_lints["lints"] == check_lints["lints"]
    return full, full_lints


def assert_syntax_clean(compiler, entry):
    result = subprocess.run(
        [compiler, "check", "--syntax-only", "--format=json", entry],
        capture_output=True, text=True, cwd=ROOT, timeout=60,
    )
    assert result.returncode == 0, (result.stdout, result.stderr)
    snapshot = json.loads(result.stdout)
    assert snapshot["diagnostics"] == [], snapshot["diagnostics"]


def main():
    compiler = Path(sys.argv[1]).resolve()
    with TemporaryDirectory() as directory:
        root = Path(directory)
        sources = root / "stage1"
        shutil.copytree(ROOT / "stage1", sources)
        entry = sources / "keelc_s1.keel"
        compiler_source, main_marker, _ = entry.read_text().partition("\nfn main() -> i64 {")
        assert main_marker, entry
        entry.write_text(compiler_source + "\n" + HARNESS, newline="\n")
        harness = root / ("snapshot" + compiler.suffix)
        subprocess.run(
            [compiler, "build", entry, "-o", harness, "--self-link", "--opt=0"],
            check=True, cwd=ROOT,
            env={**os.environ, "KEEL_BACKEND_RSP": str(compiler.parent / "keel_backend_libs.rsp")},
            timeout=300,
        )

        assert_syntax_clean(compiler, ROOT / "std/mem/mem.keel")
        pointer_types = root / "pointer_types.keel"
        pointer_types.write_text('''fn probe() {
    let _ = cast[*T](value)
    let _ = cast[*mut T](value)
}
''', newline="\n")
        assert_syntax_clean(compiler, pointer_types)

        entry = root / "example.keel"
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
        (root / "helper.keel").write_text(
            helper_prefix + padding + "pub fn value() -> i64 { return 1 }\n", newline="\n",
        )
        full, full_lints = snapshots(harness, entry)
        assert {file["path"] for file in full["files"]} == {"example.keel", "helper.keel"}
        assert not full["diagnostics"], full["diagnostics"]
        for snapshot in (full, full_lints):
            assert snapshot["symbols"] and snapshot["references"], snapshot
            assert snapshot["body_facts_available"] is True, snapshot
            refs = snapshot["references"]
            assert len({(ref["file"], ref["offset"], ref["name"]) for ref in refs}) == len(refs)
            assert sum(ref["target_file"] == "helper.keel" and ref["target_offset"] == unused_offset
                       for ref in refs) == 2
            assert sum(symbol["kind"] == "local" and symbol["name"] == "result"
                       for symbol in snapshot["symbols"]) == 1
        assert {lint["rule"] for lint in full_lints["lints"]} == {"dead_code", "unused_mut"}
        dead_code, = (lint for lint in full_lints["lints"] if lint["rule"] == "dead_code")
        assert (dead_code["file"], dead_code["offset"]) == ("example.keel", unused_offset), dead_code

        entry.write_text('''import std.err.{ErrorManagerV1, TrapInfo, TrapDecision}

struct Recovery {}
impl ErrorManagerV1 for Recovery {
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
