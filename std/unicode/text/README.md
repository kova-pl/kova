# Kova Unicode Text

`std.unicode.text` implements Unicode 16.0.0 extended grapheme cluster
segmentation and bounded canonical NFC and NFD normalization. Its property, combining
class, decomposition, and composition data is generated from the pinned
`tools/unicode16` pipeline rather than maintained by hand.

## Import

```keel
import std.unicode.text
```

The entry module `text.kova` loads the typed errors, strict UTF-8 helpers,
generated tables, segmenter, and normalizer.

## Grapheme clusters

```keel
let acute = encode_scalar_utf8(769) orelse { return 0 }
let mut cursor = graphemes("a" ++ acute ++ "b") catch |_| { return 1 }
let first = cursor.next() orelse { return 2 }
assert_eq(first.cluster.start, 0)
assert_eq(first.cluster.end, 3)
let mut rest = first.rest
let second = rest.next() orelse { return 3 }
assert_eq(second.cluster.start, 3)
assert_eq(second.cluster.end, 4)
```

`graphemes(text)` validates UTF-8 and returns a `GraphemeIter` whose `next()`
returns a `GraphemePart` with one byte-offset cluster and the cursor for the
next call. Exhaustion returns `None`. The cursor retains the source string
and current byte offset. Each call tracks segmentation state for one cluster.

The segmenter implements UAX #29 extended grapheme clusters, including:

- GB3 through GB5 for CRLF and controls;
- GB6 through GB8 for Hangul jamo and syllables;
- GB9, GB9a, and GB9b for extenders, spacing marks, and prepends;
- GB9c Indic conjunct breaks using `Indic_Conjunct_Break`;
- GB11 emoji ZWJ sequences using `Extended_Pictographic`;
- GB12/GB13 regional-indicator pairing with odd/even parity;
- GB999 fallback breaks.

`grapheme_count(text)` is a convenience terminal operation. Malformed UTF-8
returns `UnicodeTextError.InvalidUtf8` from the constructor or terminal.

## Bounded NFC

```keel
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

See `text.kova` for the reference-only Kova surface.
