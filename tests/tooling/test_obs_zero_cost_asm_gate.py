# verify_cmd: python3 -B -m unittest -v tests/tooling/test_obs_ring_abi_parity.py tests/tooling/test_obs_zero_cost_asm_gate.py && python3 -B scripts/ci_obs_zero_cost_asm_gate.py && git diff --check

import importlib.util
import stat
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts/ci_obs_zero_cost_asm_gate.py"
SPEC = importlib.util.spec_from_file_location("obs_zero_cost_asm_gate", SCRIPT)
assert SPEC and SPEC.loader
gate = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(gate)


def fake_compiler(directory: Path, help_text: str) -> str:
    path = directory / "fake-kova"
    path.write_text(f"#!/bin/sh\nprintf '%s\\n' {help_text!r}\n")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return str(path)


def supported_fake_compiler(directory: Path) -> str:
    path = directory / "fake-kova-supported"
    path.write_text(
        """#!/bin/sh
if [ "$1" = "--help" ]; then
    echo 'Build options: --obs=off|lite'
    exit 0
fi
output=''
previous=''
for argument in "$@"; do
    if [ "$previous" = "-o" ]; then output="$argument"; fi
    previous="$argument"
done
cat > "$output" <<'IR'
define void @kova_fn_scope_arena_bump() {
  ret void
}
define void @kova_fn_scope_arena_bump_typed() {
  ret void
}
define void @kova_fn_scope_arena_reset_first_chunk() {
  ret void
}
IR
"""
    )
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return str(path)


class ObservationZeroCostAsmGateTests(unittest.TestCase):
    def test_instruction_counts_ignore_labels_and_comments(self):
        ir = """
        define i64 @kova_fn_scope_arena_bump(i64 %v) {
        entry:
          %x = add i64 %v, 1
          ret i64 %x
        }
        """
        self.assertEqual(gate.instruction_counts(ir, ("scope_arena_bump",)), {"scope_arena_bump": 2})

    def test_compare_rejects_an_extra_lite_instruction(self):
        off = "define void @kova_fn_scope_arena_reset_first_chunk() {\n ret void\n}\n"
        lite = "define void @kova_fn_scope_arena_reset_first_chunk() {\n %x = alloca i64\n ret void\n}\n"
        with self.assertRaisesRegex(gate.GateError, "extra"):
            gate.compare_instruction_counts(off, lite, ("scope_arena_reset_first_chunk",))

    def test_compare_accepts_zero_delta_for_all_fast_paths(self):
        functions = "".join(
            f"define void @kova_fn_{name}() {{\n ret void\n}}\n"
            for name in gate.DEFAULT_TARGETS
        )
        report = gate.compare_instruction_counts(functions, functions, gate.DEFAULT_TARGETS)
        self.assertEqual({name: values["extra"] for name, values in report.items()},
                         {name: 0 for name in gate.DEFAULT_TARGETS})

    def test_missing_target_is_an_error(self):
        with self.assertRaisesRegex(gate.GateError, "missing"):
            gate.compare_instruction_counts("", "", ("scope_arena_bump",))

    def test_unsupported_compiler_is_a_clean_skip(self):
        with tempfile.TemporaryDirectory() as directory:
            compiler = fake_compiler(Path(directory), "Usage: fake-kova build")
            fixture = Path(directory) / "fixture.kova"
            fixture.write_text("package fixture\n")
            self.assertEqual(gate.run_gate(compiler, fixture, gate.DEFAULT_TARGETS), 0)

    def test_supported_compiler_builds_both_modes_and_checks_targets(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            compiler = supported_fake_compiler(root)
            fixture = root / "fixture.kova"
            fixture.write_text("package fixture\n")
            self.assertEqual(gate.run_gate(compiler, fixture, gate.DEFAULT_TARGETS), 0)

    def test_repository_fixture_is_scope_arena_specific(self):
        fixture = (ROOT / "tests/fixtures/obs_scope_arena_fast_path.kova").read_text()
        self.assertIn("std.mem.{ScopeArena}", fixture)
        for target in gate.DEFAULT_TARGETS:
            self.assertIn(f"fn {target}", fixture)


if __name__ == "__main__":
    unittest.main()
