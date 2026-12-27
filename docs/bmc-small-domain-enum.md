# Independent small-domain enumeration and mutation oracle

`tools/fv_verify/small_domain_enum.py` is a standalone Python BFS enumerator
for three deliberately small explicit reference models. It is an independent
validation tool: it does not import, invoke, or reproduce the production BMC,
Z3 runner, SMT encoder, compiler, or TLC. The only external dependency is the
Python standard library.

## Scope and honesty boundary

The oracle records exactly what it observed within a fixed maximum of three
explored transitions from the initial states:

- every reachable state and enabled transition edge, grouped by BFS depth;
- the shortest witness trace to a violating safety property or a requested
  reachable witness;
- `safe_within_bound` when a safety property has no failure in that bounded
  reachable set.

`safe_within_bound`, `violated`, and `reachable` are bounded observations.
They are **not** unbounded proofs, and the tool cannot promote them into one.
The serialized document repeats this contract in `check.disclaimer`,
`check.proof_scope = "bounded_only"`, and `check.is_unbounded_proof = false`.
The boundary depth records the states reachable in exactly three transitions;
no outgoing edge beyond that bound is explored. The model's explicit finite
domain makes the observed set exact for the declared bound, but the tool still
emits only bounded-evidence vocabulary.

## Reference models

| Model | Domain and behavior | Deliberate evidence |
| --- | --- | --- |
| `counter` | `count: 0..3`; guarded increment, decrement, and reset-at-bound | `count_below_three` fails at count 3; `count_nonnegative` is safe within the bound |
| `capacity_1_pool` | `used: 0..1`, `waiters: 0..2`; enqueue at most one idle waiter, guarded acquire, guarded release | `no_idle_waiter` intentionally fails after enqueue; `capacity_bounds` is safe within the bound |
| `early_termination_graph` | `phase: 0..3`, `done: 0..1`; advance, finish at phase 2, early exit at phase 1, reset from completed | `completion_barrier` fails on early exit; `phase_bounds` is safe within the bound; `completed` is reachable in three edges |

Transitions are declarative Python guards and updates, not calls into a
production verifier. Validation checks every enabled transition target against
its declared finite domain before enumeration, so a malformed reference model
fails closed instead of producing a misleading graph.

## Frozen baselines and mutation kills

Each file in `tests/fixtures/bmc_small_domain/` is a canonical UTF-8 JSON
document with one trailing LF and sorted keys/arrays. It freezes:

- the source-level model contract and its depth bound;
- per-depth `frontier_states`, accumulated `reachable_states`, and enabled
  `edges`;
- shortest failure traces and reachable witness traces;
- all mutation-kill receipts.

For every model the oracle applies three separate mutations:

1. **Missing state update**: a selected transition's target becomes the source
   state (a no-op), changing reachability/edge observations and witness traces.
2. **Missing guard**: a selected transition becomes unconditionally enabled,
   adding explicit unguarded edges without silently filtering invalid states.
3. **Empty initial-state set**: the initial set becomes empty, producing an
   explicitly empty bounded observation with zero states and edges.

Experimental no-op mutations freeze the observations before and after. The
mutator compares them structurally and refuses to report a kill unless the
difference is nonempty. The frozen records include baseline/mutant SHA-256
digests, state and edge counts, and concrete JSON difference paths. A surviving
mutation raises `OracleError`; it is never counted as success.

## Reproduce

Run from the repository root:

```sh
python -B tests/test_kov1923_small_domain_enum.py
python -B tools/fv_verify/small_domain_enum.py check
python -B tools/fv_verify/small_domain_enum.py emit counter
python -B tools/fv_verify/small_domain_enum.py kill-report capacity_1_pool
python -B tools/fv_verify/small_domain_enum.py freeze
```

`check` is the CI path: it recomputes all three observations and mutation
receipts and compares against the frozen JSON. `freeze` is for intentional
baseline updates after a reviewed model change; review the diff before
committing it. The Python suite also checks CLI exit behavior, deterministic
freeze equality, the absence of production-verifier imports, and that the
frozen files contain no merge-conflict markers.

The registered CTest target is `kova_kov1923_small_domain_enum`, which invokes
`tests/test_kov1923_small_domain_enum.py` directly.
