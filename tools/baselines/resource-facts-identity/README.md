# Resource facts and identity (KOV-1991, RFC 0061 R1)

From the repository root run `python -B tools/baselines/resource-facts-identity/inventory.py`
to check the snapshot. Review source changes before regenerating with `--write`.
Set `KOVA_BIN` to the compiler executable and run
`python -B -m unittest discover -s tests/cli/resource-facts-identity -v`.

`dimensions` maps related evidence, not lossless conversions. Empty mappings mean
no direct evidence. `references` inventories lexical consumers of named contract
and wire symbols in compiler Kova sources, not inferred dataflow or proof of use.
The unified row has no external named reader here. Follow HirValueFacts through
the wire reader to the identity and parameter-ordinal query (no ordinal selects
the result). `v4_value_slots` is positional; witness_bits packs layout evidence.
An interval upper bound alone does not prove disjointness. Target mismatch
invalidates layout evidence. Do not extend a fixed row without versioning it.

For a required capability, missing known bits mean unknown, even with flags set.
Only a known clear flag proves negation. Optional evidence distinguishes None
from Some(false) or a known empty list (explicit absence). A default clear
witness merely lacks proof. Neither unknown nor negative grants permission.
Keep existing ExecutionFacts semantics (KOV-1351); no separate execution model
or scheduler decision is introduced. No named ExecutionFacts declaration was
found in this compiler snapshot.

`identity_keys` specifies ordered tagged tuples for already canonical inputs.
Site keys extend StableItemIdentity with a projection; local ordinals require
their owner and function revision. Debug names, addresses and transient CFG
slots are not keys. Runtime resource generations distinguish successive objects
in reused storage; task and operation IDs are separate context. Missing key
parts cannot establish equality. These are reference rules, not a runtime
allocator, projection validator or guarantee that v4 carries runtime identity.
