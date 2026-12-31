# OBS and runtime feedback for KPGO v2

A profile can describe exact training events, KOBS activity and sampled hardware
events. Each channel keeps its own units and source ID. See the
[v2 record format](kpgo-v2-format.md) and [training runtime](kpgo-training-runtime.md).

## Collect and inspect

Build a native executable with its symbol sidecar and companion attribution map.
Keep all three artifacts together for each deployment.

```sh
kova build app.kova --obs=lite --pgo-map=app.kpgo.map -o app
kova pgo from-obs --map app.kpgo.map --symbols app.kova_sym --kobs worker.kobs \
  --out sampled.kpgo --report coverage.json
kova pgo inspect sampled.kpgo --format=json
kova pgo inspect sampled.kpgo --against app.kova
kova pgo diff previous.kpgo sampled.kpgo
```

The map binds the build identity, binary and sidecar digests, image-relative
ranges and location table to an embedded CBPIR catalog. The catalog supplies
identities and shapes. Its zero counters carry no evidence. Hardware imports
require the matching `--binary app` and one or more of `--perf-script`,
`--lbr-json` and `--spe-json`. Sampling periods describe the capture.

The importer pairs poll events within a worker capture by epoch, task and
sequence. A missing, zero or ambiguous location contributes to `unknown`.
Elapsed time for unresolved pairs goes into `unknown_poll_elapsed_ns`.
An allocation sample in a function's address range alone cannot identify an
allocation site. Unresolved activity creates no synthetic function or slow
row. CPU time, exact entries and branch probability remain JSON `null`
without suitable measurements. Cancellation does not establish completion.

## Native training adapter

A native trainer installs a nonallocating, nonsuspending, thread-safe callback
with `kova_pgo_slow_install` at quiescence. The callback receives a compact
catalog ID, role, v2 slow field index and unsigned increment. It must avoid
runtime reentry. Uninstall with a null callback at quiescence. The adapter is
opt-in. The existing process-wide snapshot remains process-scoped.

Bracket a measured operation with `kova_pgo_site_enter(site, role)` and
`kova_pgo_site_leave(token)`. Use role 8 for allocations and 9 for error
opportunities. For a coroutine use its canonical parent ID with B2 roles 1
(init), 6 (resume) and 7 (destroy). Only init counts as an invocation.
Task-local scope and cleanup follow the logical task across suspension.
The owning task-local slot distinguishes a child from a parent whose bindings
it inherited. Unbound and wrong-role events use `UINT32_MAX` and role zero.

A trainer must resolve compact IDs against the matching catalog, keep unknown
events separate, and reduce observations and denominators at the same scope.
The arena hook counts each admitted request once across gate retries. Cold
error opportunities count separately from actual root record allocations.
A known zero requires complete measurement. The S2 process snapshot alone
cannot supply these denominators or recover site identity.

## Safe decisions

Inspection reports raw `slow` rows and parallel `feedback.decisions`. An
unknown measurement appears as `null`. A false decision means the hint was
withheld. Only exact function or site records with known zero loss qualify.
Incomplete attribution, overflow, dropped events and missing denominators
suppress affected hints. A site also needs an exact lossless anchor. Matching
against a current catalog checks the function identity and site kind and shape.

| Counter | Minimum evidence and trigger | Advisory decision |
| --- | --- | --- |
| Chunk growth | 2,000 allocation attempts, at least 2% | Evaluate a larger automatic initial chunk |
| Oversized allocation | 2,000 allocation attempts, at least 1% | Prefer the existing oversized path early |
| Cold error allocations | 1,000 error opportunities, at most 0.5% | Prefer cold construction layout |
| Stackless suspensions | 1,000 invocations, at least 0.5 events per invocation | Favor resume and spill locality |
| Stackless fallbacks | 1,000 invocations, at least 1% | Investigate the fallback reason |

Multiple suspensions per invocation are valid. Integer threshold comparisons
avoid multiplying large counters. Experimental chunk sizing requires a
per-scope demand histogram, automatic sizing and successful reservation.
The aligned p90 candidate is capped by four times the original size, budget
and ledger. Explicit sizes stay fixed. An optional inline class must cover
both the ABI frame and observed percentile on a supported path with a known
fallback reason. Neither calculation changes admission, cleanup or accounting.

## Production review

```sh
kova pgo merge --input exact.kpgo --weight 2 --input sampled.kpgo --out candidate.kpgo
kova build app.kova --pgo-use=candidate.kpgo --pgo-report=match.json \
  --pgo-feedback=safe --pgo-strict --pgo-min-match=70 -o candidate
```

The explicit v2 report build compiles the application and analyzes the
resulting catalog. It warns that the current backend only applies v1 profiles
to code generation. The v2 hints are advisory. `safe` is the default,
`off` suppresses decisions and `experimental` permits evaluation subject to
the sizing gates. Required linker ordering fails on this backend.

An application build exports its entry package. Supply the current runtime
archive's independent root catalog to include runtime units in a map or report.

```sh
kova build app.kova --opt=0 --pgo-use=candidate.kpgo --pgo-report=match.json \
  --pgo-runtime-catalog=build/kpgo/train/runtime.kpgo --pgo-require-runtime -o candidate
```

With `--pgo-require-runtime`, the default catalog is `kpgo/train/runtime.kpgo`
beside the selected native runtime archive. Missing, measured, empty or
target-incompatible catalogs fail the build. The profile must contain a run
and a matching entry with zero site loss for every eligible runtime root.
An exact measured zero counts, and sampled entries need observations.
The denominator excludes imported definitions, protected roots and native
PAL code. It depends on the runtime modules selected for training. The CMake
full-runtime certification gate remains separate. Inspect `rt.current_fns`
and `rt.matched_entries` in the report to check coverage.

Review attribution, loss, drift and match coverage before measuring a
candidate on a disjoint holdout. Run `evaluate_capacity` and
`certify_load_grid` separately before rollout. The report leaves unmeasured
release checks null and certification false. No feedback updates live Managers.

## Reproduce the checks

With a native build containing the compiler and runtime archives, run
`KOVA_BUILD_DIR="$b" KOVA_BIN="$b/kova" python3 tests/wave053/pgo_s5/test_slice.py`.
The harness feeds counts from a C99 workload into a function record and checks
the v2 round trip, report decisions, stale sites, policy gates and unknown polls.
