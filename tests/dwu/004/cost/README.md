# KOV-2097 · Collection traversal and pull costs

Baseline: `0dbab6b2b` (also remote main at review). From the repository root in PowerShell:

```powershell
$env:PATH="C:\Users\jihua\kova-ci-parity-1091cec1\keel-llvm-sdk\bin;$env:PATH"
$env:KOVA_BIN='C:\Users\jihua\.gemini\antigravity\scratch\kova\build\win-rel\kova.exe'
python -B -m unittest tests/cli/test_kov2097_collection_cost.py -v
```

To refresh the snapshots deliberately, run `python tests/cli/test_kov2097_collection_cost.py --record`, review the diff and run the tests again. `inventory.json` indexes public declarations by source and potential clients by import. This is a lexical inventory, not a resolved call graph; imports do not prove that every symbol is used. The fixtures are executable clients and excluded from the importer census.

## Reading trace.csv

Each row starts from fresh input. Limits 0, 1, 10, 4097 and 2 mean construction, first item, first ten, exhaustion and explicit early disposal after up to two pulls respectively. Small inputs may already be exhausted at a prefix. Counts are cumulative through the observation, not deltas between rows. Input setup and printing are outside the allocation measurement; allocations count runtime audit events, not bytes or stack temporaries.

- `counting.kova`: independent `Iterator` source under generic map. Pulls count calls including the terminal miss; callbacks count successful mapped values. Scalar items have no tracked moves or destructors. At 4096 elements construction takes zero pulls and ten outputs take ten, not 4096. This bounded check detects eager draining, not a timing or universal complexity proof.
- `ownership.kova`: `from_vec` with non-Copy `Tracked` items. Pulls count consumer attempts; moves count successful ownership transfers to the consumer, not compiler copies, internal swaps or the initial handoff of the vector. No mapping callback runs. Returned items are dropped before observation; only the disposal trial explicitly releases the residual iterator before sampling. For 4096 items that trial transfers two and observes 4096 drops. Constant pull counts do **not** imply constant construction work.

## Compatibility gaps

| Surface | Current behavior | Target / separate follow-up |
| --- | --- | --- |
| `reverse` | `Vec.reverse(mut self) -> void` remains an explicit in-place operation. Generic `from_vec` now hands the owner to `VecIntoIter` in O(1), tracking `[head, tail)` without moving elements; only drop of unconsumed elements is O(remaining). No public iterator `reverse` function exists in the scanned iterator modules. | Keep in-place reversal distinct from forward consuming traversal; do not add a reverse adapter without specifying its buffering cost. |
| `SliceIter.len` | Original extent 3 after one pull; `size_hint()` reports remaining lower bound 2. | Keep the legacy extent distinct from the remaining count; use the remaining hint for capacity planning. |
| `IntIter.OutputFull` | `try_collect` into one slot from 1,2,3 returns `OutputFull`; next yields 3, so 2 was consumed. Caller sees 0 in the slot, not 1, on the tested build. | Preserve the written prefix and avoid losing the first uncollected value on retry, or explicitly specify destructive overflow. Do not assume either fix has landed. |

`legacy.txt` records the slice extent and hint, then the overflow tag, caller-visible slot and resumed value. These are observations, not endorsements of the behavior.

Open PR review at baseline: #965 (KOV-1822) touches vector slice views and non-Copy borrowing; #987 (KOV-1988) covers generic inference and Unicode cursor tests; #952 includes synchronous higher-order specialization. Recheck ownership, inference and callback behavior after integration. None is treated as part of the measured checkout.
