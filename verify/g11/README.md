# G11 verification

Run `python3 -B tests/g11/1d/test_verify.py` from the repository root.
The gate writes JSON to stdout and unittest diagnostics to stderr. It needs
Z3, Java, the preview compiler (`KOVA` overrides the path), and the TLC JAR
(`KOVA_TLC_JAR`, then `TLC_JAR`, then `/tmp/g11-tla2tools.jar`). Missing
tools fail the gate. The runner sets both source roots to this checkout.
Use `python3 -B tests/g11/1d/run_diff_matrix.py` for just the execution matrix.

Each native descriptor uses a subset of the frozen action vocabulary.
The gate builds the repository's kova-verify tool with Kova, checks all
five descriptors with TLC, and compares both generated System files byte
for byte. Native guards support equality and Boolean combinations, updates
are constant assignments, and liveness is recurring state satisfaction.
The companion modules below run directly through TLC for the richer checks.
Both layers must pass.

| Module | Native projection | Companion scope |
|---|---|---|
| Points | One selected capability, effect, frame and lock | All 16 independent masks and four effects with independent borrow, lock, pin, running, cleanup, fuel and cancellation flags per representative task. Execution preserves the tested inputs until the witness resets. |
| Policy | Single pinned task, stale or invalid proposal | Three tasks, two workers, ordered queue, delayed proposals including invalid indices, pinned and isolated tasks, duplicate wakes |
| Permits | Two-unit batch with child rollback, shrink, retirement and replacement | One resource with H=2, R=1, P=3. One ticket per task per generation, two generations. Reserved and leased sets partition live tickets. Retired tickets stay charged. |
| Cleanup | One dependent cancellation with an isolated slot | Two tasks with one or two steps each, saturated normal capacity, one slot and one execution unit, fair enqueue and service, eventual dependency |
| Fairness | Two alternating turns with shared poll and dispatch, fair cursor bookkeeping | Two continuously eligible tasks, one allowed bypass per turn, two polls per dispatch and weak fairness of aggregate poll and dispatch |

For a negative replay, copy the cleanup or fairness directory to temporary
storage. Run the matching command inside that copy. Both return 13 with a
temporal violation followed by stuttering. TLC may choose a different witness.

```sh
java -cp "$KOVA_TLC_JAR" tlc2.TLC -workers 1 -cleanup -config no-execution.cfg Cleanup.tla
java -cp "$KOVA_TLC_JAR" tlc2.TLC -workers 1 -cleanup -config unfair.cfg Fairness.tla
```

The SMT files negate guard implications, arithmetic preservation or rank
conditions. Their named obligations are checked individually. See the
[evidence report](../../reports/g11/1d/evidence_honesty_report.md) for scope
and the recorded traces. No solver runs in ordinary production builds.
