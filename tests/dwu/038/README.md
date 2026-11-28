# DWU 038 Unicode 16 Property Gate

This suite covers `std/unicode/properties` against the pinned Unicode 16.0.0
inputs under `tools/unicode16/`.

## Run

```sh
tests/dwu/038/run_tests.sh
```

Compiler resolution is:

1. `KEELC`, when set;
2. `$ROOT/build/keelc`;
3. `/Users/jihuayu/code/keel/build/keelc`;
4. `keelc` on `PATH`.

The runner creates one private scratch directory, exports it as `TMPDIR`, and
removes it on exit. It also fails if the acceptance run changes the worktree.

## Coverage

- Formatting and compilation of the checked-in property modules and vectors.
- Deterministic regeneration of `std/unicode/properties/tables.keel`.
- SHA-256 verification of every pinned UCD/Emoji input and the exact generated
  dataset digest.
- General-category, script, script-extension, combining-class, grapheme-break,
  Indic-conjunct-break, and normalization quick-check vectors.
- Binary properties, including empty-range defaults and complementary `No`
  ranges.
- Property-name loose matching, canonical property/value aliases, and
  general-category groups.
- All seven properties of strings: `Basic_Emoji`, `Emoji_Keycap_Sequence`,
  the four RGI sequence classes, and the combined `RGI_Emoji` property.
- Exact full-string matching, negative substring cases, emoji sequence
  metadata, and UTF-8 scalar decoding.
- Inclusive range iteration, indexed range access, default-valued spans,
  script-extension membership, and range counts.

The generated vector program is written only beneath the scratch directory.
`tests/dwu/038/vectors.keel` contains the stable reviewable edge vectors, while
`run_tests.py` derives the broader deterministic corpus from the pinned
`tools/unicode16` lookup at run time.
