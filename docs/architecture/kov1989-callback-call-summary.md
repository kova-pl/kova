# KOV-1989: callback call responsibilities

Scope: fixtures and observations against the supplied Windows compiler, with
source baseline `cb700b519`. The executable is an external build; its exact
source revision has not been independently established. The structured
[matrix](../../tests/fixtures/kov1989/call_summary.json) records each probe's
separate call count, retention, sharing, effects, row escape and cleanup.
It describes the specific path, not an inferred general compiler contract.

KOV-1862's [migration matrix](../../tests/cli/test_effects_hof_trait_ffi_xpkg.py)
already compares legacy `@scoped`, `@callback_send`, `@callback_sync`
with parameter qualifiers for short borrows, storage/return escape, transfer,
sharing, and migration warnings. Here legacy and parameter scoped calls both
run successfully and both reject returned callbacks (E0933). The dyn trait
probe rejects an exclusive mutable capture for a sync callback (E0729);
erasure does not establish additional sharing permission.

| Use / handoff | Callback storage | Body count | Row or view | Responsibility |
| --- | --- | --- | --- | --- |
| Immediate, R19 | no | 0, 1 or 2 | n/a | `evaluation_counts` prints one argument evaluation per call, then 0/1/2 bodies. Argument evaluation is not body invocation. |
| Lazy save | yes | 0 in save; later call in probe | n/a | holder must respect capture lifetime and cleanup. `@no_suspend` alone still permits storage. |
| `once fn`, R19/R21 (260, 279, 280) | not demonstrated | 0 rejected E0942; 1 accepted; 2 rejected E0941 | n/a | zero-execution ownership needs a defined cleanup path; do not assume invocation happened. Actual permission/cleanup fixes belong downstream. |
| `mut fn`, R21 | not demonstrated | sequential or nested | n/a | access must be exclusive during invocation; nested call rejected E0943. Sequential calls must retain both mutations. |
| Capture window, R20 (267) | scoped callback cannot escape its invocation (including joined children); ordinary callback can be saved | independent of storage | independently bounded by row owner | captures must remain valid through the last use; a retained closure needs an appropriate owned capture or longer-lived owner. |
| Immediate row, R20 (170) | no in probes | one attempted | move of borrowed row E0713; returned local view E0712 | row/view must not outlive or consume its owner. `scoped` restricts the callback, not the row result; `no_suspend` restricts effects, not storage or row lifetime. Neither alone proves row safety. |

The row probes demonstrate independent borrow checks rejecting these examples;
they do not prove that every row-escape shape is covered. Capture-window and
row-safety rules are obligations for downstream APIs, not new permissions.
Likewise, send, sync, retention, invocation mode and effects are orthogonal;
absence of a requirement does not prove that sharing or storage is safe.

## Observed gaps

* `zero_owned` passes a moved generic repeatable closure containing a unique
  ticket without invoking it. Its output is `argument, skip, after, drop 8`:
  the direct control drops, but `drop 7` is absent. Cleanup of that capture
  was **not observed**. This is not a
  successful cleanup proof, nor an actual zero-invocation `once fn` success.
* The original Windows baseline trapped in `mut_sequential` with 2 instead
  of 3. The KOV-2112 matrix requires a clean exit with both assertions intact.
  The dynamic trait probe now uses `move mut` to authorize the write locally
  and isolate the rejection of sharing a Send-only environment.
* No concurrent reentrancy or cross-task execution is tested here. KOV-1862
  contains the existing send/sync compatibility tests. No compiler, runtime,
  standard library, or permission change is included.

## Reproduce (PowerShell)

```powershell
$env:PATH = 'C:\Users\jihua\kova-ci-parity-1091cec1\keel-llvm-sdk\bin;' + $env:PATH
$env:KOVA_BIN = 'C:\Users\jihua\.gemini\antigravity\scratch\kova\build\win-rel\kova.exe'
$env:KOVA_SOURCE_ROOT = (Get-Location).Path
$env:KOVA_STD_DIR = Join-Path $env:KOVA_SOURCE_ROOT 'std'
python -B -m unittest -v tests.cli.test_kov1989_callback_matrix
```

The suite is also registered as `kova_kov1989_callback_matrix` in CTest.
Tests assert observed positive results and expected diagnostics, including the
remaining `zero_owned` observation above.
