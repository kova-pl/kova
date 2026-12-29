# KOV-2147 · MVS same-source snapshot observation matrix

**KOV-2149 live contract.** The JSON and tables below record the original
KOV-2147 observations. The runner now requires `gap_implicit24` to pass
`check` and print `7`, `9`, `11` for the first snapshot, the next snapshot and the final source. The 1 MiB case holds a mutable slice, so it still
requires both E0944 and E0712. The legacy slice control calls `bad(sl)`
to match its positional parameter and isolate the overlapping view error.
All other rows retain their recorded output or diagnostics.

Standalone baseline / fixtures / matrix for Mutable Value Semantics (MVS) same-source
argument passing. This package **does not** touch the production compiler, stdlib or
runtime, and it **does not** rewrite the legacy verdicts in
`tests/cli/test_call_site_exclusivity.py` or
`tests/stage1_conformance/r35_call_borrow_test.kova`. Those files stay the source of the
`existing_assertion` recorded for every row.

Base: `729c4aa8b` (origin/main). Compiler under test: `kova 0.5.0 (stage1 self-hosted)`,
Windows `stage1-windows-x86_64` release, SHA-256
`9D0615192233675AF659A008EA1CF63689130DD91920963025E792FF1C31B82D`.

## Layers of a row

Every entry in `baseline.json` separates three things that must never be conflated:

| Field | Meaning |
| --- | --- |
| `existing_assertion` | the legacy verdict already pinned by the cross-check tests |
| `r26_target_verdict` | the desired MVS frozen-snapshot behaviour |
| `live_observed` | what the supplied compiler **actually** did (`run` stdout or `check` diagnostics) |

The `gap_*` rows set `"pins_gap": true` and say `DESIRED … NOT observed` in their target
field: they pin an **observed rejection**, never the target guarantee. The test refuses to
let a gap row claim the target (it asserts `NOT observed` is present).

## Reproduce (PowerShell, worktree root)

```powershell
$env:PATH="C:\Users\jihua\kova-ci-parity-1091cec1\keel-llvm-sdk\bin;$env:PATH"
python -B tests/kov2147/test_matrix.py `
  "C:\Users\jihua\.gemini\antigravity\scratch\kova\build\win-rel\kova.exe"
```

Or via `KOVA_BIN` (the form CTest uses):

```powershell
$env:KOVA_BIN="C:\Users\jihua\.gemini\antigravity\scratch\kova\build\win-rel\kova.exe"
python -B -m unittest -v tests/kov2147/test_matrix.py
```

CTest name: `kova_kov2147_mvs_same_source_snapshot_matrix`.

## Observed matrix (10 test methods, 21 fixtures)

Positives (`run`, exit 0) show the snapshot observing `7` before the callee writes `9`:

| Row | Shape | Live stdout |
| --- | --- | --- |
| `orders_mut_first` | `(mut x, x)` 8-byte scalar | `7`, `9` |
| `orders_snapshot_first` | `(x, mut x)` 8-byte scalar | `7`, `9` |
| `method_receiver` | `(mut self, snap)` | `7`, `9` |
| `ordinary_copy` | pre-bound Copy local | `7`, `9` |
| `move_copy` | explicit `move` Copy candidate | `7`, `9` |
| `move_mut_local_write` | `move mut x` local write | `9` |
| `copy16` / `copy16_reversed` | 16-byte `P16{a,b}` both orders | `7`, `9` |
| `move24` | 24-byte `P24{a,b,c}`, moved candidate | `7`, `9` |
| `move_1mib` | 1 MiB (131072 × i64) heap view, moved candidate | `7`, `9` |
| `early_snapshot_side_effects` | snapshot read, then legal `a=9,b=3` | `7`, `9`, `3` |
| `legacy_pair_positive` | Pair control | `42` |
| `legacy_r35_scalar` | r35 scalar control | `10` |

Rejections (`check`, exit 1, `severity=error`):

| Row | Diagnostic |
| --- | --- |
| `reject_unique_same_source` | `E0944` cannot mutably borrow `h` … place argument in the same call |
| `reject_double_mut` | `E0944` overlapping exclusive `mut` arguments borrow `x` more than once |
| `reject_invalidated_view` | `E0712` cannot move or modify an owner while its slice is borrowed |
| `reject_local_projection_escape` | `E0712` cannot return a borrowed slice from `arr` |
| `legacy_large_negative` | `E0944` cannot mutably borrow `sl` … place argument in the same call |
| `legacy_unique_negative` | `E0944` cannot mutably borrow `cols` … place argument in the same call |

## Pinned gaps (honest, not faked)

Same-source by-value snapshots are synthesized only up to 16 bytes (trivially copyable
`Copy`). Beyond that the caller's second mention is still a same-place borrow, so it is
rejected rather than frozen by value:

| Gap row | Desired | Live |
| --- | --- | --- |
| `gap_implicit24` | accept, observe `7` | `E0944` (24-byte implicit snapshot rejected) |
| `gap_implicit_1mib` | accept, observe `7` | `E0944` + `E0712` (1 MiB view snapshot rejected) |

The large-size **positive** coverage (`move24`, `move_1mib`) is honest too: those pass a
**distinct moved candidate**, not the same-source implicit form. `move24`/`move_1mib`
observe `7` because they snapshot an independent value; they do not prove that a
same-source >16-byte implicit snapshot is synthesized.

## Migration ownership

The existing cross-check assertions currently **expect rejection** for the Large/Unique
shapes, so they agree with today's live behaviour. If R26 wants >16-byte same-source
snapshots accepted, the change lands in the borrow/HIR pass
(`compiler/kova_hir_borrow.kova`, the `E0944` place-argument synthesis) and the conformance
suites in `tests/cli` and `tests/stage1_conformance` must be migrated deliberately by the
compiler/borrow workstream. This ticket records the matrix and the ownership; it does not
perform that migration.

## Files

- `baseline.json` — machine-readable matrix (`columns`, per-row layers, `gaps`, `migration`).
- `fixtures/*.kova` — 21 minimal fixtures, each headed with existing/R26/live provenance.
- `test_matrix.py` — reproducible CLI test (10 methods) that drives the supplied binary.
- `README.md` — this report.
