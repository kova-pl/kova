# KOV-2014 → KOV-2118

`kova-ui` lives outside this repository. This native Kova harness models the
[UI ownership contract](../../docs/architecture/compiler-v051-ui.md) for
RFC-0062 R1 / RFC-0050 / R21. It does not exercise the external renderer,
thread scheduler or real UI subscriptions. A single NoticeTree slot stores a
scalar snapshot. SubscriptionOwnerGroup owns callback state until the outermost
return. TaskOwner holds one queued job until cancellation or completion.
The pump is synchronous so no wall-clock race determines the result.

Run with a stage1 containing #1024 from the repo root.

```sh
python3 -B tests/ui-view/test_cross_generation.py "$KOVA_BIN" > kov2014.json
```

Every pattern drains the original callback and job while live, detached,
after one remount, and after two remounts. The latter two reuse request
version 1. A queued completion can run without publishing. The late-result
row also supersedes version 1 while still mounted. The snapshot row copies
the first byte of Badge (66) before select. The four check-only fixtures
require rejection of the corresponding unsafe lifetimes.

The JSON contains ordered events per case. `mount` and `route` identify the
parent, `drain` the generation and `publish` the visible value. Callback,
unwind, complete and drop IDs encode generation × 10 plus group 1 or 2,
or 5 + job version. `delivery` lists accepted callbacks. `cleanup` and
`drop_counts` come from actual State destructors. Any missing, extra or
reordered event fails before the report is written.
