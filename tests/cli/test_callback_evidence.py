"""Callback capabilities are checked at the argument and capture boundaries."""

import pytest


@pytest.mark.parametrize("site", ["trait", "impl", "generic_impl"])
def test_trait_erasure_cannot_hide_callback_requirements(kova, site):
    attr = "@callback_sync(job)"
    source = f"""
trait Host {{ {attr if site == "trait" else ""}
    fn apply(self, job: fn() -> i64) -> i64
}}
struct Runner[T] {{ item: T }}
{"impl[T] Host for Runner[T]" if site == "generic_impl" else "impl Host for Runner[i64]"} {{
    {attr if site != "trait" else ""}
    fn apply(self, job: fn() -> i64) -> i64 {{ return job() }}
}}
fn main() {{}}
"""
    errors = kova.diagnostics(kova.source("trait.kova", source))
    assert any(e["code"] == "E0905" and "trait methods" in e["message"] for e in errors), errors


def test_inline_qualifier_and_synthetic_metadata_have_no_declaration_layout(kova):
    (kova.directory / "producer").mkdir()
    library = kova.source("producer/hooks.kova", """package hooks
@io
@callback_sync(transform)
pub fn apply(n: i64, transform: @no_suspend fn(i64) -> i64) -> i64 {
    return transform(n)
}
""")
    assert b"W0921" not in kova.run("check", library).stderr
    metadata = kova.run("check", library, "--emit-bmeta").stdout
    (kova.directory / "hooks.bmeta").write_bytes(metadata)
    (kova.directory / library).unlink()
    consumer = kova.source("main.kova", """import hooks.{apply}
@io
fn main() -> i64 { return apply(5, |n| { return n }) }
""")
    assert b"W0921" not in kova.run("check", consumer).stderr
    declaration = kova.source("layout.kova", "@no_suspend fn f() {}\n")
    assert b"E0921" in kova.run("check", declaration, status=1).stderr
