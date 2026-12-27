# Kova Unicode Text

`std.unicode.text` streams Unicode scalar values, Unicode 16.0.0 extended
grapheme clusters, and UTF-16 code units. It also implements bounded canonical
NFC and NFD normalization. Its property, combining
class, decomposition, and composition data is generated from the pinned
`tools/unicode16` pipeline rather than maintained by hand.

## Import

```kova
import std.unicode.text
```

## Iteration and counting

```kova
let text = "你好👨‍👩‍👧‍👦"
assert_eq(text.len(), 31)
assert_eq(scalars(text).count(), 9)
assert_eq(graphemes(text).count(), 3)
assert_eq(utf16(text).count(), 13)
```

All three constructors take O(1) time and retain the source with O(1) cursor
state. `next()` returns a value and the remaining cursor, so the original
cursor can be reused. Scalars are `i64` code points. UTF-16 yields `u16` code
units with the high surrogate before the low surrogate and no BOM.

`count()` visits each remaining scalar once and does not allocate.
`nth(index)` uses a zero-based index relative to the cursor. It reads only as
far as needed and returns `None` for negative or exhausted indices. Grapheme
segmentation reads and caches one scalar of lookahead at a boundary.

Legacy byte slicing can yield ill-formed UTF-8. Each `count()` returns `-1`
if its remaining input is malformed. `next()` and `nth()` can still return
values from the valid prefix and stop at the first malformed scalar.
`std.text.char_count(text)` remains a compatibility spelling for
`scalars(text).count()`.

## Grapheme clusters

```kova
let acute = encode_scalar_utf8(769) orelse { return 0 }
let cursor = graphemes("a" ++ acute ++ "b")
let first = cursor.next() orelse { return 2 }
assert_eq(first.cluster.start, 0)
assert_eq(first.cluster.end, 3)
let rest = first.rest
let second = rest.next() orelse { return 3 }
assert_eq(second.cluster.start, 3)
assert_eq(second.cluster.end, 4)
```

`GraphemeCluster` retains the source and exposes a half-open UTF-8 byte span.
`cluster.as_bytes()` borrows that span from the cluster without copying it.
For a typed error on an ill-formed input use `grapheme_count(text)`. To limit
the work on a single cluster, use `cursor.next_bounded(max_scalars)`. It
returns `LimitExceeded` for negative budgets or when the next cluster exceeds
the scalar budget, and `InvalidUtf8` upon reaching a malformed scalar.

The segmenter implements UAX #29 extended grapheme clusters, including:

- GB3 through GB5 for CRLF and controls;
- GB6 through GB8 for Hangul jamo and syllables;
- GB9, GB9a, and GB9b for extenders, spacing marks, and prepends;
- GB9c Indic conjunct breaks using `Indic_Conjunct_Break`;
- GB11 emoji ZWJ sequences using `Extended_Pictographic`;
- GB12/GB13 regional-indicator pairing with odd/even parity;
- GB999 fallback breaks.

## Bounded NFC

```kova
let limits = stream_safe_nfc_limits(64 * 1024, 64 * 1024)
let acute = encode_scalar_utf8(769) orelse ""
let normalized = nfc("e" ++ acute, limits) catch |error| {
    return if error == UnicodeTextError.LimitExceeded { 1 } else { 2 }
}
let expected = encode_scalar_utf8(233) orelse ""
assert_eq(normalized, expected)
```

`nfc(text, limits)` performs canonical decomposition, canonical ordering, and
canonical composition. Hangul is decomposed and composed algorithmically.
Composition exclusions from Unicode 16 are respected because compositions are
read from the generated table.

`nfd(text, limits)` performs the same bounded canonical decomposition and
ordering without composition. It uses the same UTF-8 validation and limits.

`NfcLimits` makes the resource boundary explicit:

- `max_input_bytes` rejects oversized inputs before decoding.
- `max_output_scalars` bounds the canonical decomposition workspace and the
  final scalar sequence.
- `max_combining_run` bounds consecutive non-starters after decomposition.
  Exceeding it returns `UnicodeTextError.LimitExceeded` instead of growing an
  adversarial reorder buffer.

`stream_safe_nfc_limits(...)` sets the combining run to 30, matching UAX #15
stream-safe text guidance. `default_nfc_limits()` uses a 1 MiB input/output
budget and a 256-scalar combining run for general use. `nfc_bounded(...)` is a
convenience wrapper over the three individual limits.

Negative limits and every exceeded bound produce `LimitExceeded`. Invalid
UTF-8 produces `InvalidUtf8`; the normalizer never substitutes replacement
characters.

## Generated data

`tables.kova` is generated deterministically:

```bash
python3 -B std/unicode/text/generate_tables.py
```

The generator invokes `tools/unicode16/generate.py` in a temporary directory,
then emits only the segmentation and NFC ranges needed by this package. The
module records the Unicode version, the tools dataset SHA-256, and a payload
digest. Regenerating over the same pin is byte-identical. Do not edit
`tables.kova` by hand.

## Tests

Run the acceptance gate from any working directory:

```bash
bash tests/dwu/039/run_tests.sh
```

The runner resolves the compiler in this order: explicit `KOVA`, the
checkout's `build/kova`, then `kova` from `PATH`.

The gate verifies:

- byte-for-byte regeneration of the Unicode 16 table module;
- all 1,093 official `GraphemeBreakTest.txt` vectors;
- all 19,965 official `NormalizationTest.txt` rows, covering 37,505 unique
  NFC input/expected assertions;
- explicit input, output, combining-run, stream-safe, and invalid-UTF-8
  failures;
- embedded U+0000, bounded workspace growth, cursor evacuation, and UTF-8
  helper visibility;
- RI pairs, ZWJ sequences, Hangul, CRLF, prepend, and Indic conjunct edges;
- temporary-directory cleanup and `dirty_files=0`.

The CTests `kova_std_unicode16_conformance` and `kova_kov2050_unicode_iteration`
run the official grapheme, NFC, and NFD vectors and the cursor acceptance
checks. They print fixture denominators and decoder traversal counts. The
memory-audited cursor fixture also checks that the allocation delta is zero.

See `text_reference.kova` for the reference-only Kova surface.
