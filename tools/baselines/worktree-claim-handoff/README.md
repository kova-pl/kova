# KOV-1913: local worktree handoff experiment

This isolated test harness models RFC 0057 claim and handoff behavior. It consumes
KOV-1588 `inspect ai-context` tasks and KOV-1909 API-surface classification. It
does not alter Kova's CLI, the scheduler, source files, or production state.
The SQLite database, two detached worktrees, and fixture repository belong to a
temporary directory; they are not user worktrees.

The local coordinator serializes claims and publishes with SQLite transactions,
logical expiry, fencing generations, persisted receipts and result versions.
Each lease's write set is validated as the exact canonical body-only resource;
unrelated, wildcard, broader, or contract grants are rejected. Publication
independently compares declaration identities and public contracts, so a
classifier-compatible public addition cannot pass a body-only lease. Spending
is bounded by the tighter of the persisted claim budget and current task budget;
increasing it requires a new claim. After a publication, changed dependencies or
acceptance commands require `refresh_baseline` with the latest result version.
The refresh accepts only the published target body and public declarations, so
stale-body overwrites remain fenced.
The caller supplies a freshly captured current snapshot; the coordinator does
not observe external filesystem mutations atomically. Production use would need
an authoritative snapshot/patch mechanism and a trusted execution boundary.
Acceptance completion and token usage are caller-provided test evidence, not
verified command executions or measured usage.

## Replay

The implementation and integration checkpoints are `b85a44291` and
`f1297f891`, followed by validation hardening `548326e78`; base commit `16f7d8cb2aecd1202e2be20cab1f4a68b0842745`.
The tested binary reports `kova 0.5.0 (stage1 self-hosted)` and is supplied
externally. The fixture declares `aarch64-apple-darwin`, 64-bit pointers, and
`fixture-assumed` ABI; `inspect api-surface` does not emit these fields, so this
is an explicit comparison fixture, not an independently verified compiler ABI.
Inputs lacking complete target identity are rejected.

```sh
KOVA_BIN=/Users/jihuayu/code/keel/build/main-rel/kova \
  python3 -B -m unittest -v tests/cli/test_kov1913_worktree_handoff.py
```

The suite checks conflict with simultaneous independent SQLite connections,
independent resources, expiry and fenced recovery, stale body/contract/dependency,
acceptance deltas, idempotent receipts, malformed inputs, budget and acceptance
claims, body-scope additions, write-set broadening, published-baseline refresh,
and a new-interpreter replay. The negative stale recovery case checks
that the winning result, revision, generation and publication count remain
unchanged. `needs_review` handling is exercised with an injected classifier
report; target incomparability uses real classifier output. Acceptance order and
duplicate handling use constructed task arrays because the CLI normalizes them.
The policy dependency is an explicit fixture manifest, not an inferred
cross-module dependency closure; the metrics module is the unrelated control.

The test suite uses local fixture changes; there is no cross-machine consistency,
production scheduler integration, independently attested acceptance execution,
or atomic patch to real sources. Snapshot acquisition outside the transaction
cannot prevent an external writer from changing files after capture. Thus these
results are a local model and do not establish production safety.

For [KOV-1920](https://linear.app/jihuayu/issue/KOV-1920), replay the command
above independently and review these limitations before treating this as a
handoff input. Linear rechecked on 2026-12-28: KOV-1913 blocks KOV-1920; both are Ready.
KOV-1920 also has other blockers; this replay does not resolve them.

Local verification: the 21-test unittest suite passed three consecutive runs;
the CTest 85/83/86 group passed, as did three consecutive 86 CTest runs.
The C++ LOC guard passed at 15,371 / 15,466 in this worktree; both boundary audits passed,
and all four changed files had CR=0. CTest was configured in a temporary
directory, with its public compiler path symlinked to the prebuilt binary.
The CTest whitelist explicitly includes this suite so it runs by default.
