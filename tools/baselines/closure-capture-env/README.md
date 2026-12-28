# Closure capture authorization and environment responsibility (KOV-2107)

This is a baseline/matrix artifact. It does not change compiler, stdlib or
runtime semantics, and it does not expose `bind`. `bind` stays an internal,
retired representation only.

Built on `origin/main` `0a3345a8f`, which already contains PR #994 / KOV-1896
(ticket 71, `tools/baselines/closure-capture-escape/matrix.json` and
`tests/cli/test_kov1896_closure_capture_escape.py`). Only the delta over that
matrix is probed; task-permission and generic-iterator suites are reused.

## Run

From the repository root with `keel-llvm-sdk` on `PATH`:

```powershell
$env:PATH = "C:\Users\jihua\kova-ci-parity-1091cec1\keel-llvm-sdk\bin;$env:PATH"
$env:KOVA_BIN = "C:\Users\jihua\.gemini\antigravity\scratch\kova\build\win-rel\kova.exe"
python -B tools/baselines/closure-capture-env/collect.py $env:KOVA_BIN
python -B -m unittest tests/cli/test_kov2107_closure_capture_env.py -v
```

`collect.py` records observations without applying the ticket literals. The
unittest compares the frozen `matrix.json` and reruns each probe independently
against the built compiler.

Local run on `0a3345a8f` with the Windows build above:

- `test_kov2107_closure_capture_env.py` — **15/15 OK** (two printed open boundaries).
- Reused `test_kov1896_closure_capture_escape.py` — 5 tests, OK (4 expected failures).
- Reused `tests/cli/iter-inference-baseline` — 4/4 OK.

## Delta cases

The original results below are historical. The live matrix now requires one final `drop 71` after both reads. At `041c03247`, calling a shadowing integer produces `E0202` during checking, and labeled legacy construction produces `E0101` followed by `E0200`.

| Case | Current (`0a3345a8f`) | Target | Verdict |
| --- | --- | --- | --- |
| Implicit mutable write in closure | `E0203` needs `mut` binding | `E0203` (same rule) | MATCH |
| Write after borrow | runs; closure prints pre-write `read 7`, then `drop 9` | MVS capture snapshot (recorded) | DIFF |
| Read-only inside `move` closure | `read 71`, `read 71` | repeatable reads | MATCH |
| Unexecuted `once` closure | `E0942` dropped without invocation | ticket names `E0709` | DIFF |
| Retained/stored callback | captured + non-capturing forms run | same | MATCH |
| User identifier `bind` | `fn bind` and `bind(41)` legal; function shadowed by value then called crashes (`0xC0000005`) | must remain legal | MATCH / DIFF |
| Legacy `bind[Sealed](...)` | `E0200` unresolved identifier | `E0920` retired construction | DIFF |
| Ordinary function named `bind` | runs `42` | legal | MATCH |

## Zero new public `bind`

Checked independently of the ticket:

- Parser: `compiler/kova_syntax_arena.kova` has no reserved-keyword table; `at_kw` compares text against `TOK_IDENT`, so `bind` is contextual.
- Completion: the closed 54-entry list in `compiler/driver_lsp_query_nav.kova` contains no `bind`.
- Prelude: `compiler/kova_hir_model.kova` knows only Copy/Send/Sync/Drop/Sized/From; no `bind`.
- Query: `kova query bind --layer=all --json --schema=3` returns only existing library members (`TcpListener.bind`, `HttpServer.bind`, `TaskLogFields.bind`, ...), no keyword or new type.
- Migration: the only `bind` route is the retired build-script message (`E0920: ... use T { ... }`), not a language or stdlib symbol.

## Historical gaps at `0a3345a8f`

1. Unexecuted `once` closure is rejected by `E0942`, not `E0709`; legacy `test_m16_closures.py` pins `E0709` and is an expected failure on this base.
2. When a function `bind` is shadowed by a value and then invoked, the *program* crashes (`0xC0000005`; the harness normalizes the child status to signed `-1073741819`; Python raw child status may appear as `3221225477`) instead of producing a diagnostic. A plain `bind(41)` (no shadow) runs `42`, and `bind(bind(41))` runs `43`. This is an identifier/call-dispatch boundary, not a keyword residence; it is recorded and printed by the suite.
3. Legacy source `bind[Sealed](value: 1)` reports `E0200`, while the retired build-script parser reports `E0920`.
4. Write-after-borrow acceptance reflects MVS capture isolation; no rejecting rule is asserted here.

## Reproducibility

- `tools/baselines/closure-capture-env/matrix.json` — frozen observations and target literals.
- `tools/baselines/closure-capture-env/schema-v1.json` — JSON shape for the matrix.
- `tools/baselines/closure-capture-env/collect.py` — independent observation runner.
- `tests/cli/test_kov2107_closure_capture_env.py` — the registered CTest suite.
