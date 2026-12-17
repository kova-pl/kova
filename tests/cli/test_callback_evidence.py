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
