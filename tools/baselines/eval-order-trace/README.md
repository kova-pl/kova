# Evaluation order and failure traces (KOV-1894)

Run from the repository root with the LLVM SDK `bin` on `PATH`:

```sh
python -B tools/baselines/eval-order-trace/runner.py /path/to/kova
KOVA_BIN=/path/to/kova python -B -m unittest discover -s tests/cli/eval-order-trace -v
```

The first command collects observations without applying the test expectations.
Keep its output when comparing compiler revisions. The second checks the frozen
traces in `test_trace.py`. A mismatch calls for review, not an automatic change
to either the language or the snapshot.

## Observed on Windows

Debug and Release agreed. The two argument calls printed 1 then 2 and produced
12. The false left operand skipped the RHS. The compile-time probes produced
the same values, including a skipped division by zero; they cannot establish
the order of observable calls or cleanup during constant evaluation.

| Path | Observable sequence after entering the case |
| --- | --- |
| Early return | Drop 3, defer, Drop 2, value 42 |
| Explicit Err | Drop 4, errdefer, defer, error 8 |
| Caught failure | fail, Drop 5, defer, success 9; no rollback |
| Failed construction and replacement | fail, errdefer, defer, partial Drop 1, replacement failed, old Drop 6, error 7 |
| Cancellation | request, flag confirmed, Drop 7, defer, joined; no rollback |
| Trap | Separate process, exit 101, diagnostic containing `KOV1894 isolated trap` |

The worker checks `is_canceled()` after `cancel_current()` and reaches scope
end normally. This observes a confirmed cancellation flag, not forced unwinding
or the join result. The trap check requires abnormal exit and the marker, not
a specific exit code or any particular cleanup trace.

## Draft expectations for review (RFC 0048, 0010 R3, 0034)

Preserve argument order and short-circuiting across modes. Run each owned
value's logical Drop exactly once. A handled error should not trigger the
handler scope's errdefer on success. A failed RHS propagated with `?` should
leave the original owner responsible for its value. The lock should remain
unavailable after the guard's last read until scope exit, but explicit consume
should release it before the next probe. The observed unlock and Drop events
describe logical effects only, never allocator reuse or physical reclamation.

Keep cancellation rollback and trap cleanup open for semantic review. Before
promoting observations to language requirements, recheck the ticket's Blocks
relations and compare any newly available evaluator paths independently.
