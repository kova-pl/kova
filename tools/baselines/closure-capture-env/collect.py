"""Observe the current closure capture/environment behavior for KOV-2107.

This collector never rewrites the probes and never applies the ticket's target
literals. Run it from the repository root with the LLVM SDK `bin` on PATH:

    python -B tools/baselines/closure-capture-env/collect.py /path/to/kova

The output is the raw `check`/`run` evidence for each probe. The frozen, human
readable baseline is `matrix.json` next to this file; the unittest suite
(`tests/cli/test_kov2107_closure_capture_env.py`) compares both independently.
"""

import argparse
import json
from pathlib import Path
import subprocess


ROOT = Path(__file__).resolve().parents[3]
FIXTURES = ROOT / "tests/cli/closure-capture-env"
CASES = (
    "implicit_mut",
    "write_after_borrow",
    "readonly_move",
    "unexecuted_once",
    "retained_callback",
    "retained_callback_plain",
    "user_bind_fn_value",
    "user_bind_shadow_call",
    "legacy_bind_construct",
    "legacy_bind_fn_ident",
)


def environment():
    import os
    env = dict(os.environ)
    env["KOVA_SOURCE_ROOT"] = str(ROOT)
    env["KOVA_STD_DIR"] = str(ROOT / "std")
    return env


def run(command):
    return subprocess.run(command, cwd=ROOT, env=environment(), capture_output=True,
                          encoding="utf-8", errors="replace", timeout=120)


def collect(compiler):
    observations = {}
    for case in CASES:
        source = FIXTURES / f"{case}.kova"
        check = run([compiler, "check", source, "--format=json"])
        diagnostics = json.loads(check.stdout)["targets"][0]["diagnostics"]
        entry = {"check_exit": check.returncode, "diagnostics": diagnostics}
        if not diagnostics and case not in ("user_bind_shadow_call", "user_bind_fn_value"):
            program = run([compiler, "run", source])
            entry.update(run_exit=program.returncode,
                         stdout=program.stdout.splitlines(), stderr=program.stderr)
        observations[case] = entry
    return observations


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("compiler")
    print(json.dumps(collect(parser.parse_args().compiler), indent=2))
