"""Effect groups keep their own line and a stable canonical order."""

import pytest


def test_effect_group_round_trip(kova):
    source = kova.source("group.kova", "@no_suspend   @pure @no_alloc\nfn example() {}\n")
    kova.run("check", source)
    kova.run("fmt", source)
    assert (kova.directory / source).read_text().splitlines()[0] == "@pure @no_alloc @no_suspend"
    kova.run("fmt", "--check", source)
    kova.run("check", source)


@pytest.mark.parametrize("prefix", ["@pure @no_alloc ", '@deprecated("old") @pure\n', "@pure\n\n", "@pure\npub @no_alloc\n"])
def test_declaration_layout_still_restricted(kova, prefix):
    source = kova.source("layout.kova", prefix + "fn example() {}\n")
    assert "E0921" in {d["code"] for d in kova.diagnostics(source)}
