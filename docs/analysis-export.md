# Typed analysis export

`keelc check --emit-analysis=analysis.json entry.keel` writes a
`keel.analysis.v1` JSON document after the typed frontend succeeds. The option
also works with `keelc build` and `keelc entry.keel`. A project invocation must
resolve to one entry. On a frontend error, diagnostics follow the normal CLI
output format and the destination is left alone.

`--analysis-filter=<name>` selects declarations by bare or qualified annotation
name, exact package name, or a dot-delimited package prefix. Referenced types
needed by the selected declarations, their signatures, and their exported bodies
are included. The `symbols` array supplies linked declarations and their
signatures. Pure helper bodies and generated closure bodies are available here
when reached from a selected body. Follow `link_name` to join function bodies
and symbols. Qualified names describe source identities and include type
arguments on specializations.

## Types, layouts, and defaults

`structs` and `enums` describe named types. `synthetic_types` describes generated
array, tuple, and closure-environment types. Source spelling in the `type` and
`return_type` members is accompanied by the resolved encoding in `type_ref` and
`return_type_ref`. Nominal type references use `struct:<link_name>` and
`enum:<link_name>`. References can be composed with wrappers such as `ref:`,
`opt:`, and `slice:`.

`pointer_bytes`, `byte_order`, and `target_triple` describe the target
configuration. `size_bytes` and `align_bytes` are the target allocation size
and alignment. Field alignments describe placement within their containing
record. `repr` and `align` describe declared layout attributes. Layouts of
open generics are null. The layout fingerprint hashes the target layout and
by-value member shapes, so a change to a field default leaves it stable.

The compile-time evaluator supplies `default_value` as a typed term.
`default_bytes_hex` uses lowercase hex. `default_encoding` is `target` for
target-order bytes with zero padding and `utf8` for owned text bytes. A
constant containing text or storage references can have a typed value with no
native byte image. A field without a default has `has_default: false` and null
default values. `default_eval_error` describes unavailable evaluation, for
example a default on an open generic.

Use `std.meta.size_of[T]()`, `std.meta.align_of[T]()`, and the
`offset_bytes`, `size_bytes`, `align_bytes`, `has_default`, and
`default_value` members of field descriptors for compile-time access to the
same facts. Field descriptors follow the normal reflection visibility rules.

## Bodies and source locations

The `kir_body` wire representation is an array of typed terms. A term is a
JSON array with an operation followed by ordered operands. Nested arrays
represent nested expressions. Atoms preserve their exact spelling, including
literal quotes and type encodings. The first term is the typed `FN` header
and gives each lowering-time parameter binding. Instructions such as `LET`
carry their resolved binding types. Open generic declarations and external
declarations have a null body.

`calls` records resolved targets and source spans. The `term` member identifies
the corresponding call shape inside the body. Identical terms are
disambiguated by source occurrence within that body. Indirect calls may have
a null callee, and dynamic calls name their trait contract. The effect record
includes the declared guarantees, inferred suspension, and source spans for
`while`, `unsafe`, and C interop.

Spans use the same project-relative file spelling as compiler diagnostics.
Lines and byte columns start at one. Byte offsets start at zero. Ends are
exclusive. `sources` supplies each referenced file's ID, path, package, and
SHA-256 of the bytes analyzed by the frontend. `packages` supplies the
contract hashes for linked packages.
