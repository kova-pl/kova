"""Run the combined offline verification and integration-baseline audits."""

from pathlib import Path
from typing import Any

from tools.fv_verify.fv2_full_stack_gate import run_full_stack_fv_signoff
from tools.fv_verify.repo_audit import changed_paths
from tools.fv_verify.std_autoharness import run_bv64_autoharness_on_std_math

FUNDAMENTAL_SYNTAX_FILES = frozenset({
    "compiler/lexer.kova",
    "compiler/parser.kova",
    "compiler/syntax.kova",
    "compiler/annotations.kova",
})


def run_fv3_full_stack_signoff(repo_root: Path) -> dict[str, Any]:
    base_report = run_full_stack_fv_signoff(repo_root)
    changed = changed_paths(repo_root)
    syntax_touched = sorted(FUNDAMENTAL_SYNTAX_FILES.intersection(changed))
    std_touched = [path for path in changed if path.startswith("std/math/")]
    std_result = run_bv64_autoharness_on_std_math(repo_root)
    std_ok = bool(std_result["accepted"] and std_result.get("readonly_preserved"))
    return {
        **base_report,
        "gate_passed": (
            base_report["gate_passed"]
            and base_report["lean_module_count"] >= 20
            and std_ok
            and not syntax_touched
            and not std_touched
        ),
        "std_autoharness_accepted": std_ok,
        "std_math_paths_touched": std_touched,
        "fundamental_syntax_files_touched": syntax_touched,
    }
