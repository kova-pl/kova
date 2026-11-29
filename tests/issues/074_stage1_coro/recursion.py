"""Check lowered call sites and the fatal packet from a recursive task."""
import os
from pathlib import Path
import subprocess
import sys
import tempfile

root = Path(__file__).resolve().parents[3]
compiler = Path(sys.argv[1] if len(sys.argv) > 1 else root / "build/keelc").resolve()
fixture = Path(__file__).with_suffix(".keel").resolve()
with tempfile.TemporaryDirectory() as directory:
    temp = Path(directory)
    env = {**os.environ, "KEEL_STD_DIR": str(root / "std"), "KEEL_STACK_SLAB": "1",
           "KEEL_CRASH_OUT": str(temp / "failure.trap")}
    for mode in ("-O0", "--release"):
        output = temp / "recursion.kir"
        subprocess.run([compiler, "check", fixture, mode, f"--emit-kir={output}"],
                       cwd=temp, env=env, check=True)
        kir = output.read_text()
        for name, callee in (("leaf", None), ("direct", "direct"), ("even", "odd"), ("odd", "even"),
                             ("print_down", "print_down"), ("recurse_on_fiber", None)):
            body = kir.split(f"\nFN {name} ", 1)[1].split("\nENDFN", 1)[0]
            expected = int(callee is not None and mode == "-O0")
            assert body.count("(call keel_trap_if_stack_budget_exceeded ") == expected, (mode, name, body)
            if expected:
                assert f'(call keel_trap_if_stack_budget_exceeded (str "{callee}"))' in body
    finite = temp / "finite.keel"
    finite.write_text("fn sum(n: i64) -> i64 { if n == 0 { return 0 }; return n + sum(n - 1) }\n"
                      "fn main() { assert_eq(sum(3), 6) }\n")
    subprocess.run([compiler, "run", finite, "--release", "--sanitize=mem", f"--emit-kir={output}"],
                   cwd=temp, env=env, check=True, timeout=60)
    assert '(call keel_trap_if_stack_budget_exceeded (str "sum"))' in output.read_text()
    packet = temp / "failure.trap"
    for mode in ("-O0", "--release"):
        packet.unlink(missing_ok=True)
        result = subprocess.run([compiler, "run", fixture, mode, "--sanitize=mem", "--coro-mode=stackful"],
                                cwd=temp, env=env, capture_output=True, text=True, timeout=60)
        assert result.returncode == 101, result
        assert any(f"STACK_BUDGET_EXCEEDED in {name} (" in result.stderr
                   for name in ("odd", "even")), result
        assert packet.read_bytes()[:4] == b"TRAP"
