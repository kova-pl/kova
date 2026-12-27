# KOV-1981 first-party newtype derive pilot

This suite pins the existing `@derive`/`@comptime_derive` path at base
`822fd338f`. It adds no compiler keyword, implicit conversion, or HIR rewrite.

## Covered

- An unconstrained single-private-field newtype gets `pub fn new(value: i64) -> Self`; its semantic signature matches `HandId.new`.
- A checked constructor is valid only as a handwritten `try_new` bound to a predicate and error mapping.
- Multi-field structs are rejected with `E0827` at the struct declaration and the message directs users to a handwritten constructor.
- Existing `new`/`try_new` bodies are never overwritten. Duplicate trait defaults are disambiguated as `$tr$<Trait>$<method>`; when a handwritten method exists, derive suppresses both defaults and only the source-backed method remains.
- Generated constructors have no file/line source map origin; diagnostics from a rejected multi-field derive point at the struct span.
- `@unique` constructors consume once; use-after-move is `E0208`.
- R16: `@repr(.transparent)` inherits none of `Eq`, `Ord`, `Hash`, `Clone`, or `Debug`. A float wrapper is rejected for all five; a business ID opts in explicitly.

## Honest gaps for KOV-2028 / KOV-1983

- Generated derive members are `pub` only; there is no per-target visibility override. Field privacy is still supplied by the private field modifier.
- `fn new` default bodies materialize. `fn try_new(value) -> Result[Self, E]` defaults do not; the pilot keeps it handwritten (`checked_handwritten.kova`) and pins the compiler gap (`E0202`, return type mismatch).
- The pilot does not claim an automatic predicate/error-mapping protocol. A checked newtype must currently bind both explicitly in its handwritten constructor.

## Reproduce

```powershell
$env:PATH="C:\Users\jihua\kova-ci-parity-1091cec1\keel-llvm-sdk\bin;$env:PATH"
$env:KOVA_BIN=(Resolve-Path ../kova/build/win-rel/kova.exe).Path
$env:KOVA_SOURCE_ROOT=$pwd.Path
$env:KOVA_STD_DIR="$pwd\std"
python -B -m unittest discover -s tests/cli/first-party-newtype-derive-pilot -v
```

CTest name: `kova_kov1981_first_party_newtype_derive_pilot`.
