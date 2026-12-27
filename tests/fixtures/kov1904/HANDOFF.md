# KOV-1904 handoff: same effect, different business trace

This fixture pack is test-only. It does not change `compiler/`, `std/`,
`runtime/`, or any C++ production source.

## Contract

- Ordering: the charge commit must be causally reachable from the save commit.
  Sequence order without a cause edge is `Indeterminate`, never `Pass`.
- Callback: zero or one callback commit/ack is allowed; a second explicit
  callback commit or ack is `DuplicateCommit`.
- Cancellation: an explicit `CancelObserved` attempt with no later commit or
  ack is `CancellationException` and permits retry after cleanup.
- Commit states are operation-local `ChargeCommitState` and
  `CallbackCommitState`. Both distinguish `CommittedBeforeTimeout` from
  `CommitUnknown`. There is no shared `Failure` type.
- Counts are computed from explicit `attempt`, `ack`/`confirm`, `commit`, and
  `cleanup` operations. Effects, error status, annotations such as `@retry`,
  and function names are metadata and do not affect counts or verdicts.

## Fixtures

- `protocol_trace_v1.json`: canonical machine-readable trace corpus and
  expected verdicts/counts. It contains ten cases, including adversarial
  checks for missing callback evidence, unlinked cancellation cleanup,
  operation-local enum misuse, and duplicate commits with unrelated cause
  edges.
- `protocol_trace_judge.kova`: executable plain-Kova predicates over the same
  business traces. It emits one JSON object per case.
- `tests/cli/test_kov1904_same_effect_business_trace.py`: independent JSON
  reference evaluator plus executable-fixture parity checks.

## Downstream use for KOV-2029 (`200`) and `199`

Consume `protocol_trace_v1.json` by `schema`, case `id`, and `expected`.
For retry decisions use `expected.retryability`, which is derived from the
business trace only:

| Verdict | Retryability |
| --- | --- |
| `Pass` | `Forbidden` (already committed) |
| `DuplicateCommit` | `Forbidden` |
| `OutOfOrder` | `Forbidden` |
| `Indeterminate` | `Unknown` |
| `Unknown` | `Unknown` |
| `CancellationException` | `Permitted` |

Do not derive retryability from `effect_mask`, `error_status`, `@retry`, or an
annotation name. Pair `explicit_cancellation_before_commit` with
`charge_commit_unknown` to see identical effect/status metadata produce
different, evidence-backed outcomes.
