#!/usr/bin/env python3
"""Check the extension boundary in a checkout, including unstaged changes."""
import argparse
from pathlib import Path
import subprocess

ROOT = Path(__file__).resolve().parents[1]
RULES = ("goosedb_cursor_rule", "ui_callback_rule")


def check(base):
    if base:
        def git(*args):
            return subprocess.check_output(["git", *args], cwd=ROOT, text=True)

        changed = set(git("diff", "--name-only", "--no-renames", "-z", base, "--").split("\0"))
        changed.update(git("ls-files", "--others", "--exclude-standard", "-z").split("\0"))
        blocked = sorted(path for path in changed if (
            path.startswith(("std/", "contracts/", "compiler/kova_syntax")) or
            path in {"compiler/query_fingerprints.kova", "compiler/kova_hir_check.kova"} or
            Path(path).suffix in {".c", ".cc", ".cpp", ".cxx", ".h", ".hpp"}
        ))
        if blocked:
            raise SystemExit("Framework boundary changed in " + ", ".join(blocked))
    fixture = (ROOT / "tests/verify/test_framework_signoff.kova").read_text(encoding="utf-8")
    for rule in RULES:
        module = ROOT / "tests/verify/framework" / (rule + ".kova")
        if not module.is_file() or "import framework." + rule not in fixture:
            raise SystemExit("Missing external fixture for " + rule)
        for path in (ROOT / "compiler").rglob("*.kova"):
            if rule in path.read_text(encoding="utf-8"):
                raise SystemExit(f"External rule {rule} referenced in {path}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--base", default=None)
    check(parser.parse_args().base)
