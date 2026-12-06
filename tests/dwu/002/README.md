# DWU `w1-002` Acceptance Tests

These tests cover Kova's pinned Unicode 16.0.0 generator and generated lookup
tables. Run them from any working directory:

```bash
bash tests/dwu/002/run_tests.sh
```

The suite verifies:

- every vendored UCD input against its SHA-256 pin;
- rejection of an input manifest that omits a source consumed by the builder;
- byte-identical output across repeated runs, reversed input-manifest order,
  different process hash seeds, and an in-place rerun of read-only outputs;
- the exact stable dataset SHA-256 and its documented hash recipe;
- single-read lookup verification and rejection of missing table-artifact pins;
- Git attributes that keep vendored inputs verbatim and golden artifacts LF-only;
- read-only artifact modes and absence of staging files;
- interrupted publication that leaves the prior artifact read-only and intact;
- byte-for-byte equality with `golden/unicode16_tables.json` and
  `golden/unicode16_manifest.json`, plus the manifest-pinned size and SHA-256
  of the generated C header;
- property, value-alias, range, general-category-group, and
  property-of-strings lookups at ASCII, BMP, astral, surrogate, noncharacter,
  unassigned, Hangul, Indic, and emoji edge points;
- the six ECMAScript `v` mode sequence properties plus the combined `RGI_Emoji`
  property;
- all 19,965 `NormalizationTest.txt` rows and all 1,093
  `GraphemeBreakTest.txt` rows for the supported NFC and extended grapheme
  cluster behavior;
- compilation and execution of a C11 consumer of the generated static header;
- rejection of a tampered generated table via the dataset digest.

All generated outputs are written beneath a `TemporaryDirectory`, which is
removed when the suite finishes. The Python entry point disables bytecode
generation so a passing run leaves the worktree clean.

`golden/` stores the canonical JSON tables and manifest. The 1.3 MB C header is
generated rather than checked in and is validated against its manifest pin and
the C11 consumer compile test. Regenerate the JSON and manifest pair only when
the pinned data or deterministic emitter is intentionally changed:

```bash
temporary=$(mktemp -d)
python3 tools/unicode16/generate.py --output-dir "$temporary"
cp "$temporary/unicode16_tables.json" "$temporary/unicode16_manifest.json" tests/dwu/002/golden/
```
