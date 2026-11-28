# DWU w1-013: JSON Schema 2020-12

This gate validates the Kovar `std.schema.json2020` package. Compilable bridge
sources use `.keel`; package documentation and `.kova` naming use Kovar.

## Run

```sh
tests/dwu/013/run.sh
```

The runner format-checks the new sources, compiles each test binary in a fresh
temporary directory, runs it from the repository root, and removes the
temporary directory on exit. Set `KOVAR_BIN` or `KEELC` to override the default
compiler path.

Expected final line:

```text
dwu-013 acceptance PASS
```

## Coverage

- Pinned 2020-12 dialect and required-vocabulary declaration.
- Rejection of unsupported dialects and unknown required vocabularies.
- Optional known annotations and optional unknown vocabularies.
- `$id`, `$anchor`, `$defs`, `$ref`, and recursive child-instance references.
- `$dynamicAnchor` / `$dynamicRef` dynamic-scope override behavior.
- `unevaluatedProperties` annotations from `$ref`, `allOf`, `anyOf`,
  `patternProperties`, and `dependentSchemas`.
- Self-reference cycle detection and bounded reference-depth failure.
- Composition, conditionals, array containment, required members, numeric and
  string bounds, Unicode length and letter properties, and structured JSON
  Pointer diagnostics.

## Fixtures

`fixtures/dialect.json` pins the supported vocabulary set.
`fixtures/unsupported_dialect.json` and `fixtures/unknown_vocabulary.json` are
negative compile fixtures. The remaining schemas cover recursive references,
dynamic scope, evaluated-location propagation, cycles, and reference limits.
