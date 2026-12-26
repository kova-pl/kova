# Bounded finite-state model v1

`kova.bmc.model.v1` is a standalone, explicit state-graph input contract, not
`kova.smir.state_machine.v1` or the typed SMIR proposed in KOV-1624. It borrows
versioned names, stable IDs and source spans, but does not implement that IR's
expressions, fairness, assumptions, profiles, or lowering. The structural JSON
Schema is `tools/fv_verify/bmc_model_v1.schema.json`; cross-reference and domain
checks require the Python validator as well. This contract performs no checking.

Each integer variable has inclusive finite `min` and `max`; every explicitly
listed state gives exactly one integer value for each variable. State IDs,
variable IDs, actor IDs, action IDs, and goal IDs share one global namespace.
`init` is nonempty; `terminal` has no outgoing actions. An action is one edge
with an actor, source and destination; its required `frame` is exactly the set
of variables unchanged across that edge. Repeated edges can have different IDs.
All behavior is represented by listed edges; no implicit stuttering is added.
The complete listed state universe need not be the Cartesian product of domains.

Each required safety goal's `holds_in` identifies exactly the states where it
holds; omitted states fail the goal. In particular, out-of-goal states remain in
the model and must never be filtered out. `max_steps` is the maximum number of
transitions explored from an initial state; a consumer checks every visited state,
including the initial state. Deadlocks are not automatically safety failures.
Liveness, fairness and unrecognized fields are rejected. **Bounded results must
never be promoted to unbounded proofs.** The fixed disclaimer is required in
every input; no solver, proof result, TLC, or compiler integration is provided.

`source_map` separately maps IDs to source file and 1-based line/column spans;
end coordinates are exclusive. Mappings are optional and cannot repeat IDs.
The full canonical JSON includes this map, so it is not a semantic hash and may
vary with source paths. JSON object keys and every array (all arrays are sets)
are sorted deterministically by the Python canonicalizer, with ASCII JSON
escaping, compact separators and one trailing LF, encoded as UTF-8. Duplicate
JSON keys, malformed inputs and unsupported versions are rejected. Ordering of
arrays has no semantic meaning; IDs and source paths are case-sensitive.

Run from the repository root (Python standard library only):

```sh
python -B tests/test_kov1922_bmc_model.py
python -B tools/fv_verify/bmc_model.py tests/fixtures/bmc_model/counter.json
```

The golden counter deliberately has a reachable failing safety state; the
two-step example records both frame conditions. Validation checks structure and
local consistency, not reachability, completeness, actual solver behavior, or
whether a producer's source mapping accurately represents its source.
