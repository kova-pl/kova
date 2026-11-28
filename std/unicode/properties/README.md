# Kovar Unicode 16.0.0 Properties

`std.unicode.properties` provides dependency-free Unicode 16.0.0 code-point,
range, alias, and property-of-strings queries. The checked-in
`tables.keel` is generated from the pinned UCD and Emoji inputs under
`tools/unicode16/`; no network access or host Unicode database is used.

The current bridge compiler consumes `.keel` source names. The intended Kovar
language extension remains `.kova`.

## Import

```keel
import std.unicode.properties
```

## Dataset identity

```keel
let info = dataset()
assert_eq(info.unicode_version, "16.0.0")
assert_eq(info.sha256, dataset_sha256())
assert_eq(dataset_integrity_ok(), true)
```

The same identity is available as `UNICODE_VERSION` and `DATASET_SHA256`.

`dataset_sha256()` returns the pinned `unicode16_manifest.json` dataset digest:

```text
2a6f2d6a242e53bbfb7bc3a9fcf5dfcf7182cbcb798abf9465412565d64f0515
```

Downstream consumers such as `kovar-script` can compare this value with the
digest published by the SDK before accepting a linked table set.

## Names and aliases

Property names and ordinary values use Unicode loose matching. ASCII case,
space, tab, CR, LF, hyphen, and underscore differences are ignored.

```keel
assert_eq(canonical_property("gc"), Some("General_Category"))
assert_eq(canonical_property("scx"), Some("Script_Extensions"))
assert_eq(canonical_value("gc", "Letter"), Some("L"))
assert_eq(canonical_value("ccc", "Above"), Some("230"))
assert_eq(canonical_value("Emoji", "true"), Some("Yes"))
```

`property_alias_count()` and `property_alias_at()` expose the canonical
property's accepted aliases. Unknown properties and values return `None`.

## Code-point queries

```keel
assert_eq(general_category(0x41), Some("Lu"))
assert_eq(script(0x30FC), Some("Common"))
assert_eq(combining_class(0x0301), Some(230))
assert_eq(matches_code_point(0x41, "gc", "Letter"), true)
assert_eq(matches_code_point(0x1F600, "Emoji", "yes"), true)
assert_eq(matches_property(0x41, "Alphabetic"), true)
```

`General_Category` groups (`L`, `LC`, `Letter`, and the other standard groups)
are accepted. `Script` and `Script_Extensions` remain distinct:

```keel
let extensions = script_extensions(0x30FC) orelse { return 1 }
assert_eq(extensions.len(), 2)
assert_eq(extensions.at(0), Some("Hiragana"))
assert_eq(extensions.at(1), Some("Katakana"))
assert_eq(extensions.contains("Kana"), true)
```

`Kana` is the standard alias for the `Katakana` script value. Use
`script_extensions(...).contains(...)` or
`has_script_extension(...)` for set membership.

Binary property queries accept an empty value (meaning `Yes`) or any Unicode
spelling of the `Yes`/`No` value:

```keel
assert_eq(matches_code_point(0x1F600, "Emoji", ""), true)
assert_eq(matches_code_point(0x41, "Emoji", "No"), true)
```

`property_value()` returns `None` for `Script_Extensions` and properties of
strings; use `script_extensions()` and `matches_string()`, respectively.

## Properties of strings

The six ECMAScript `v`-mode string properties plus the combined `RGI_Emoji`
property are available. Matching is for the complete code-point sequence, not
a substring.

```keel
assert_eq(matches_string("🇨🇳", "RGI_Emoji"), true)
assert_eq(matches_string("#️⃣", "Emoji_Keycap_Sequence"), true)
assert_eq(matches_string("A", "RGI_Emoji"), false)
```

Sequence metadata is exposed without requiring callers to decode emoji syntax:

```keel
assert_eq(string_sequence_count("RGI_Emoji"), Some(3790))
assert_eq(string_sequence_length("Emoji_Keycap_Sequence", 0), Some(3))
assert_eq(string_sequence_code_point("Emoji_Keycap_Sequence", 0, 0), Some(0x23))
```

## Ranges

`ranges(property, value)` returns a `RangeWalk` over inclusive, maximal
code-point ranges. It includes default-valued spans, merges adjacent matching
records, and handles general-category groups and script extensions.

```keel
let mut ascii = ranges("ASCII", "Yes") orelse { return 1 }
let range = ascii.next() orelse { return 1 }
assert_eq(range.first, 0)
assert_eq(range.last, 0x7F)
```

`range_count()` and `range_at()` provide indexed access. For binary properties,
`Yes` and `No` produce complementary ranges. Property-of-strings queries do not
have code-point ranges and return `None`.

## Generation

`tables.keel` is deterministic. Regenerate and verify it with:

```sh
python3 -B std/unicode/properties/generate_tables.py
python3 -B std/unicode/properties/generate_tables.py --check
```

The generator reads `tools/unicode16/UNICODE16_INPUT_MANIFEST.json`, verifies
all pinned input hashes, rebuilds the canonical tables, and embeds the table
payload plus the dataset digest. It never reads the network.

## Tests

```sh
tests/dwu/038/run_tests.sh
```

The DWU 038 runner verifies formatting and compilation, regenerates the pinned
tables in a temporary directory, derives property/alias/range/string vectors
from `tools/unicode16`, checks the dataset digest, and removes all compiler
scratch state on exit.
