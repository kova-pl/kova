# Standard library API recommendations (v1)

[`contracts/std_api_manifest.json`](../contracts/std_api_manifest.json) is a curated subset of the live library under the [0.5 design charter](std-design-charter-v050.md). It does not change Query, freeze experimental modules, or replace the B0 snapshot or the module tiers in `contracts/std_core_manifest.json`.

Each `entries` row has one `primary` per `(intent, target, ownership)`. Ownership describes the relevant value: `owned` result, `borrow` shared input, `borrow_mut` exclusive input, or `move` consumed input. Declaration IDs are fully qualified names including the declaring type for methods. They survive file moves and line changes and are not compiler-generated IDs. A rename needs an explicit migration, not a new recommendation for the same key.

Optional `experts` are specialized alternatives, not synonyms. `aliases` maps compatibility IDs to replacement IDs; follow the chain to the preferred declaration. `alias_policy` hides compatibility constructors such as `create` from recommendations, retains them through 0.5.x and schedules no removal. This does not add a compiler deprecation. `reexports` lists alternate import paths for the same declaration, not wrappers. Omitted lists and maps are empty.

## Handoffs

- R15: `byte_len` and `byte_slice` use bytes, `scalars(text).count()` counts Unicode scalar values and is the preferred replacement for `char_count`. `graphemes(text)` uses Unicode 16.0.0 extended grapheme boundaries, and `utf16(text)` yields UTF-16 code units. String `as_bytes` is `target_only`, not a live ID. Runtime tracing belongs to 213 and migration to 219.
- R16: `std.cmp` and `std.hash` contracts are distinct from experimental `std.derive` helpers. `legacy_keys` records existing container constraints without recommending them. `internal` is excluded from public suggestions. Trace and migration remain with 222 and 231.
- R19: `positional_roles` gives existing examples of domain types, policy enums, request values and configuration structs. Calls remain positional; no named arguments. Consumer cost belongs to 263.
- R20: `stage` separates collection traversal, adapters and terminals. Vec uses its traversal protocol, Slice uses the slice iterator factory, and Map and Set describe the hash containers, not invented methods on `Map` or a `Set` declaration. Further specialist coverage and examples belong to 268/273.

Run `python -B tests/tooling/test_std_api_manifest.py -v` from the repository root. The source check covers declaration names, not runtime behavior or signature compatibility.
