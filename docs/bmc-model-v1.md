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

## Running the bounded backend

From a source checkout with Python 3 and Z3 on PATH, use the built compiler.
Set `KOVA_SOURCE_ROOT` to the checkout when the binary lives outside the build tree.

```sh
build/local-dev/kova verify --backend=z3-bmc --depth=1 --json tests/fixtures/bmc_model/counter.json
build/local-dev/kova verify --backend=z3-bmc --depth=2 tests/fixtures/bmc_model/counter.json
```

The first command returns `bounded_safe` (0). The second returns a replayed
counterexample (10). The backend checks depth zero through the requested
depth, up to the smaller of 256 and the model's `max_steps`. Each listed
action is one atomic actor choice. Use `--deadlock` to also check for a
nonterminal state without an enabled action. Interleavings give no hardware
weak-memory guarantee. Use `--solver PATH` to override `Z3_BIN` or PATH and
`--timeout-ms N` for a budget from 1 to 120000 milliseconds (default 10000).

`--json` emits `kova.verify.bmc.v1`. Only complete bounded coverage can exit 0.
Invalid arguments, invalid models and solver infrastructure errors exit 2.
A native contract verifier timeout exits 2 with `solver_timeout`.
Bounded search timeout, unknown, exceeded budgets and traps exit 10. `--emit-receipt PATH`
writes a dedicated bounded receipt. `--check-receipt PATH` runs fresh checks
and returns 11 for a stale or missing receipt on an otherwise safe run.
No bounded result authorizes check elimination.

The optional `kova.bmc.contracts.v1` envelope contains `schema`, a v1 `model`
with empty actions and distinct state valuations, `types` mapping each field
to its signed or unsigned scalar type, and `contracts` keyed by action name.
Each contract supplies an actor, source span without ID, finite inputs as
`[type, min, max]`, a Boolean `requires` expression and simultaneous `writes`.
Expressions use prefix arrays such as `["add", ["old", "count"], ["input", "n"]]`.
Unwritten fields retain their values. Every enabled post-state must be listed.
The native verifier cross-checks the grounded table and well-definedness
conditions before the bounded search. See `tests/test_kov1927_bmc_transition.py`
for a complete producer example. A trap encountered during grounding blocks
the run even if its source state would be unreachable within the bound.
