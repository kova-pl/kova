# KOV-1915 refund replay for KOV-2125, KOV-1921 and KOV-1987

Read `refunds_v1.json` by schema and case ID. Each case starts with `inputs.pay`
for order 11, user 22, USD 100 (KOV-1912 R23). Resolve names in `prepare`,
`steps[].input` and `events` against `inputs`. Wire schema 0 is quarantined.
Schema 1 carries the proposed resulting aggregate version, so a command expects
`version - 1`. An accepted event retains the decoded payload including its key.
Replay only `events` in order. Compute signed ledger entries as positive Paid
and negative Refunded and compare key, revision and delta at every position.

Both prepared requests decide on revision 1 before either append. The steps
choose the serialization order. A stale contender needs a fresh decision.
The explicit rebased request in the first schedule exceeds remaining credit.

`requests` records actual TCP operations after payment. A lost reply injects
a commit timeout after durability. A disconnect suppresses processing before
commit. Both produce the same missing receipt. Only a matching read plus a
successful audit can resolve the client's uncertainty. A restart reopens the
client journal. An unresolved transaction retains the original cause and the
read error in the step result. `terminal.pending` holds unresolved remote IDs
even when `terminal.local` is CleanedUp. `terminal.refunded` is server truth,
never client authorization to retry. KOV-1904 save and charge denote the
event insert and durable payout respectively, scoped to one key.

Run from the repository root with KOVA_BIN pointing at a stage1 executable.

```sh
KOVA_SOURCE_ROOT=$PWD KOVA_STD_DIR=$PWD/std python3 -B tests/outcomes/test_kov1915.py
```

Pass Replay for offline event checks or Loopback for the scheduled SQLite/TCP
faults. The schedules are deterministic interleavings without worker threads.
