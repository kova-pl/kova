"""Exercise source-to-object ownership across the experimental PIR boundary."""
import os
from pathlib import Path
import subprocess

import pytest


@pytest.fixture
def compile_v2(tmp_path):
    compiler = Path(os.environ.get("KOVA_BIN", "build/kova")).resolve()
    env = dict(os.environ, KOVA_PIR_PIPELINE="1", KOVA_STAGE_MEM_TRACE="1",
               KEEL_FRONTEND_CACHE="0", KEEL_CGU_CACHE="1", KEEL_NO_CACHE="0",
               KEEL_GLOBAL_CACHE_DIR=str(tmp_path / "cache"),
               KOVA_CACHE_GC_INTERVAL_SECONDS="disabled")
    source = tmp_path / "main.kova"
    output = tmp_path / "out"

    def build(expr, *flags, fail=False):
        source.write_text(f"fn main() -> i64 {{ return {expr} }}\n")
        result = subprocess.run([compiler, "build", source, *flags, "-o", output],
                                env=env, text=True, capture_output=True, timeout=90)
        trace = result.stderr + result.stdout
        if fail:
            assert result.returncode > 0, trace
        else:
            assert result.returncode == 0, trace
            assert trace.index("v2_typed_hir") < trace.index("v2_verified_pir") < trace.index(
                "v2_frontend_released") < trace.index("pir verified obligations 1")
        return output, trace
    return build


def test_llvm_executes_after_release(compile_v2):
    for value in [7, 42]:
        binary, trace = compile_v2(value, "--backend=llvm", "--verify-llvm")
        assert trace.index("pir verified obligations 1") < trace.index("v2_llvm_emit")
        assert subprocess.run([binary], timeout=10).returncode == value
    previous = binary.read_bytes()
    _, error = compile_v2("unknown_name", fail=True)
    assert "v2_llvm_emit" not in error
    assert binary.read_bytes() == previous


@pytest.mark.parametrize("target,magic", [("x86_64-unknown-linux-gnu", b"\x7fELF"),
                                          ("x86_64-pc-windows-msvc", b"\x64\x86")])
def test_direct_object_identity_and_cache(compile_v2, target, magic, tmp_path):
    flags = ("--emit-obj", "--backend=direct-strict", "--target=" + target)
    for value in [17, 1234567890123]:
        obj, trace = compile_v2(value, *flags)
        assert trace.index("pir verified obligations 1") < trace.index("v2_direct_emit")
        data = obj.read_bytes()
        assert data.startswith(magic)
        assert b"\x48\xb8" + value.to_bytes(8, "little") + b"\xc3" in data
        obj.unlink()
        obj, trace = compile_v2(value, *flags)
        assert "v2_cgu_hit" in trace and "v2_direct_emit" not in trace
        assert obj.read_bytes() == data
    for ref in (tmp_path / "cache" / "v2-cgu").rglob("*.ref"):
        ref.write_bytes(b"broken")
    obj, trace = compile_v2(value, *flags)
    assert "v2_direct_emit" in trace and obj.read_bytes() == data


def test_reject_unmodeled_program(compile_v2):
    output, trace = compile_v2("1 } fn other() -> i64 { return 2", fail=True)
    assert "unsupported:" in trace and "v2_llvm_emit" not in trace
    assert not output.exists()

@pytest.mark.parametrize("expr,value", [("2 + 3 * 4", 14), ("(5 + 4) * 6 - 12", 42),
                                        ("3 - 11", -8), ("37 + 0", 37)])
@pytest.mark.parametrize("level", [0, 2])
def test_closed_arithmetic(compile_v2, expr, value, level):
    opt = f"--opt={level}"
    exe, trace = compile_v2(expr, opt, "--backend=llvm", "--verify-llvm")
    assert subprocess.run([exe], timeout=10).returncode == value % 256
    if expr == "37 + 0":
        assert f"pir optimizer changes {int(level > 0)}" in trace
    obj, trace = compile_v2(expr, opt, "--emit-obj", "--backend=direct-strict",
                            "--target=x86_64-unknown-linux-gnu")
    assert "v2_direct_emit" in trace
    assert b"\x48\xb8" + value.to_bytes(8, "little", signed=True) + b"\xc3" in obj.read_bytes()


def test_overflow_never_publishes(compile_v2, tmp_path):
    output, trace = compile_v2("9223372036854775807 + 1", "--emit-obj",
                               "--backend=direct-strict", "--target=x86_64-unknown-linux-gnu", fail=True)
    assert "v2_direct_emit" not in trace and not output.exists()
    assert not list((tmp_path / "cache" / "v2-cgu").rglob("*.ref"))


def test_publication_failure_never_commits_cache(compile_v2, tmp_path):
    (tmp_path / "out").mkdir()
    output, trace = compile_v2(9, "--emit-obj", "--backend=direct-strict",
                               "--target=x86_64-unknown-linux-gnu", fail=True)
    assert "v2_direct_emit" in trace and output.is_dir()
    assert not list((tmp_path / "cache" / "v2-cgu").rglob("*.ref"))


def test_direct_strict_never_falls_back(compile_v2):
    flags = ("--emit-obj", "--verify-llvm")
    output, trace = compile_v2(4, "--backend=direct-strict", *flags, fail=True)
    assert "unsupported:" in trace and "v2_llvm_emit" not in trace
    assert not output.exists()
    output, trace = compile_v2(4, "--backend=direct", *flags)
    assert "v2_llvm_emit" in trace and "v2_direct_emit" not in trace
    assert output.stat().st_size > 0
