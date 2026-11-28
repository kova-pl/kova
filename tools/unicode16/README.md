# Kovar Unicode 16.0.0 Tables

This directory contains Kovar's pinned Unicode 16.0.0 data pipeline. The
generator reads vendored UCD text files, never the network, and produces a
canonical JSON table set, a C-compatible static header, and a manifest with the
dataset SHA-256 digest. The generated header is intended for Kovar C ABI
consumers and `*.kova` FFI bindings such as the future `std/unicode.kova`
runtime.

## Pinned Inputs

`UNICODE16_INPUT_MANIFEST.json` pins the Unicode 16.0.0 archive and every
vendored input by SHA-256. The payload under `data/16.0.0/` covers:

- general categories, canonical combining classes, and canonical
  decompositions from `UnicodeData.txt`;
- property and property-value aliases;
- binary properties, script assignments, and script extensions;
- grapheme cluster breaks, Indic conjunct breaks, and extended pictographic;
- NFC/NFD/NFKC/NFKD quick checks, composition exclusions, and canonical
  composition data;
- the Unicode Emoji 16.0 properties of strings needed by ECMAScript `v` mode:
  `Basic_Emoji`, `Emoji_Keycap_Sequence`, all RGI sequence classes, and the
  combined `RGI_Emoji` property;
- the official `GraphemeBreakTest.txt` and `NormalizationTest.txt`
  conformance suites used by the acceptance tests.

`load_input_manifest()` verifies every digest before parsing and rejects
manifests that omit any UCD source consumed by the builder. Any mirror,
reordering of manifest entries, or process hash seed produces the same table
bytes because all ranges, aliases, sequences, and mappings are sorted and
merged deterministically.

## Generate

```bash
python3 tools/unicode16/generate.py \
  --output-dir /tmp/kovar-unicode16
```

The output directory receives three files, each with mode `0444`:

- `unicode16_tables.h`: self-contained C11-compatible static lookup tables and
  small inline binary-search helpers;
- `unicode16_tables.json`: the canonical table source used by `lookup.py` and
  by cross-language verification;
- `unicode16_manifest.json`: input digests, artifact sizes and digests,
  lookup counts, and the dataset SHA-256.

The generated files contain no timestamps, absolute paths, random identifiers,
or host-specific values. Re-running the generator over the same pin is a
byte-for-byte no-op, including when an existing read-only output is replaced.
The staging file is made read-only before replacement, so an interrupted rerun
cannot publish a writable artifact.

## Digest Contract

The dataset digest is:

```text
SHA-256 over sorted "<artifact-sha256>  <artifact-path>\n" lines
```

Only `unicode16_tables.h` and `unicode16_tables.json` are table artifacts; the
manifest itself is excluded to avoid a self-reference. The input-set digest
uses the same recipe over the pinned relative UCD paths. Both recipes are
recorded in the generated manifest.

## Lookup Semantics

`lookup.py` exposes alias-aware code-point and string-property queries:

```python
import sys
sys.path.insert(0, "tools/unicode16")
from lookup import Unicode16Tables

tables = Unicode16Tables("/tmp/kovar-unicode16")
assert tables.matches_code_point(0x41, "gc", "Letter")
assert tables.matches_code_point(0x30FC, "scx", "Kana")
assert tables.matches_string("\U0001F1E8\U0001F1F3", "RGI_Emoji")
assert tables.nfc("e\u0301") == "\u00e9"
```

The reader requires manifest entries for both table artifacts, verifies each
payload once, and parses the same verified JSON buffer it hashes.

Property names and ordinary property values use Unicode loose matching (case,
whitespace, hyphens, and underscores are ignored). General-category groups
such as `L`, `LC`, and `Letter` are supported. `Script` and
`Script_Extensions` remain distinct. Properties of strings match complete
code-point sequences, not substrings.

The reader also implements Extended Grapheme Cluster segmentation (UAX #29,
including GB9c, GB11, and regional-indicator rules) and NFC (UAX #15,
including Hangul composition and full composition exclusions).
