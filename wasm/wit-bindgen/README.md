# WASI P2 WIT worlds and deterministic binding fixtures

This directory contains DWU 158's self-contained WIT compatibility corpus,
validator, canonical lowering model, and golden import/export fixtures. It does
not change `keelc`, shared runtime ABI headers, or CLI wiring; those integration
ownerships remain with V5.

## Pinned worlds

The corpus is pinned to WASI Preview 2 `0.2.0` package versions:

| World | Purpose |
| --- | --- |
| `wasi:cli/command@0.2.0` | CLI environment, stdio, terminal handles, clocks, filesystem, random, and the `wasi:cli/run` export |
| `wasi:http/proxy@0.2.0` | HTTP request/response resources, outgoing requests, and the `incoming-handler` export |
| `wasi:clocks/imports@0.2.0` | Reusable clocks world used by the proxy world include |
| `keel:wit-bindgen-fixtures/lifecycle@0.1.0` | Explicit own/borrow/release/drop fixture surface |

The underlying interfaces cover `wasi:io` (`error`, `poll`, `streams`),
`wasi:clocks` (`monotonic-clock`, `wall-clock`), `wasi:cli` (including terminal
handles), `wasi:filesystem` (`types`, `preopens`), and `wasi:http` (`types`,
`incoming-handler`, `outgoing-handler`). `wasi:random` is included because both
pinned worlds depend on it.

`wit/manifest.json` records the exact SHA-256 of every `.wit` file, the direct
imports and exports of every world, the declaring package, and the upstream
tag/provenance. The WIT text is a curated compatibility contract derived from
those upstream releases rather than a wholesale mirror of every optional WASI
interface.

## Layout

- `wit/`: pinned WIT packages and `manifest.json`
- `wit_bindgen/`: stdlib-only lexer, parser, resolver, lowering model, generator,
  pin manifest checker, and lifetime trace checker
- `golden/`: checked-in byte-identical output for all pinned worlds
- `generate.py`: checkout-local CLI entry point

Generated output for each world contains:

- `imports.keel`: deterministic Keel import surface and lowered C-ABI externs
- `exports.keel`: deterministic Keel export stubs for the canonical C ABI
- `bindings.h`: C11 canonical types, own/borrow handle types, drops, imports,
  and exports
- `bindings.c`: deterministic resource-drop wrappers and trap export stubs
- `handles.json`: canonical resource handle table, function ownership, and
  result lowering metadata
- `SHA256SUMS`: hashes of the five generated artifacts in canonical order

`golden/generation.json` pins every world artifact and the complete source WIT
digest.

## Canonical ABI fixture rules

- Imported and exported functions are sorted by direction, module, canonical
  WIT function id, and C symbol. Types are emitted in stable dependency order.
- Primitive scalars and `u32` resource handles are passed directly.
- Strings, lists, options, results, tuples, records, variants, and aliases are
  represented by named C structs; inputs are passed by `const` pointer and
  aggregate outputs use explicit out-pointers.
- Every non-constructor function returns `keel_wit_status`. WIT `result<T, E>`
  uses `KEEL_WIT_STATUS_OK`/`KEEL_WIT_STATUS_ERR` plus `out_ok` and `out_err`
  when the corresponding arm is non-unit.
- Constructors return an owned `u32` handle directly.
- Bare resource values are owned handles and have exactly one drop entry point.
  `borrow<T>` handles never have a drop. (The resolver also accepts the
  component-model spelling `own<T>` as a compatibility form, but pinned WIT
  uses the WIT-standard bare spelling.) Resource aliases such as HTTP
  `headers = fields` retain distinct named own/borrow typedefs that delegate to
  the underlying resource handle.
- Generated output contains no timestamps, absolute paths, hash-randomized
  ordering, or source-directory names. Repeated runs and different
  `PYTHONHASHSEED` values are byte-identical.
- Non-constructor export stubs return `2` (`KEEL_WIT_STATUS_TRAP`) in both Keel
  and C fixtures. Constructors return handle `0` as an explicit placeholder.

## Commands

Validate the pinned corpus:

```sh
python3 -B wasm/wit-bindgen/generate.py validate \
  --wit wasm/wit-bindgen/wit
```

Verify or rewrite the pin manifest:

```sh
python3 -B wasm/wit-bindgen/generate.py manifest \
  --wit wasm/wit-bindgen/wit \
  --output wasm/wit-bindgen/wit/manifest.json

python3 -B wasm/wit-bindgen/generate.py manifest \
  --wit wasm/wit-bindgen/wit \
  --output wasm/wit-bindgen/wit/manifest.json \
  --check
```

Regenerate or verify the golden fixtures:

```sh
python3 -B wasm/wit-bindgen/generate.py generate \
  --wit wasm/wit-bindgen/wit \
  --out wasm/wit-bindgen/golden

python3 -B wasm/wit-bindgen/generate.py generate \
  --wit wasm/wit-bindgen/wit \
  --out wasm/wit-bindgen/golden \
  --check
```

Generate one world with `--world command`, `--world wasi:http@0.2.0/proxy`, or
another manifest world id/name.

## Lifetime traces

`handles.json` drives a small dynamic ownership model used by the acceptance
suite and available from the CLI:

```text
own stream-owner wasi:io/streams@0.2.0#output-stream
borrow stream-borrow stream-owner
release stream-borrow
drop stream-owner
```

Comments are `//` because canonical resource ids contain `#`. The checker
rejects a second drop, a drop through a borrow, a borrow whose owner is dropped,
and exit with any live owned or borrowed handle.

```sh
python3 -B wasm/wit-bindgen/generate.py lifetime \
  --handles wasm/wit-bindgen/golden/wasi-cli-command-0.2.0/handles.json \
  --trace tests/dwu/158/fixtures/valid_lifecycle.trace
```

## Acceptance

```sh
bash tests/dwu/158/run_tests.sh
```
