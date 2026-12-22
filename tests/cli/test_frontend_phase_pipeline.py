"""Exercise queued generic bodies through both frontend output paths."""

import json

import pytest


@pytest.mark.parametrize("emit_kir", [False, True])
@pytest.mark.parametrize("allocates", [False, True])
def test_generated_body_effects_are_verified(kova, emit_kir, allocates):
    body = 'let text = f"{n}"; return n' if allocates else 'return n'
    source = kova.source("phase_pipeline.kova", f"""
@no_alloc
fn leaf[T](n: T) -> T {{ {body} }}
@no_alloc
fn middle[T](n: T) -> T {{ return leaf[T](n) }}
@no_alloc
fn caller() -> i64 {{ return middle[i64](7) }}
""")
    args = ["check", "--format=json", source]
    if emit_kir:
        args.append("--emit-cbpir=phase_pipeline.kir")
    result = kova.run(*args, status=1 if allocates else 0)
    report = json.loads(result.stdout)
    diagnostics = report["targets"][0]["diagnostics"] if "targets" in report else report["diagnostics"]
    codes = {item["code"] for item in diagnostics}
    if allocates:
        assert "E0834" in codes, diagnostics
    else:
        assert not codes, diagnostics
        if emit_kir:
            kir = (kova.directory / "phase_pipeline.kir").read_text(encoding="utf-8")
            assert "FN middle$i64$" in kir
            assert "FN leaf$i64$" in kir
