# Legacy Offline Formal Verification Harness (`tools/fv_verify/`)

> **DEPRECATED**: The offline Python regex source-model verifier (`typed_hir_bridge.py`,
> `kova_verify_cli.py`, `structured_vc_prover.py`, and `lean4/`) is **deprecated** and
> disconnected from the real Kova compiler frontend.

## Replacement: Native In-Compiler `kova verify`

Formal verification is now built directly into the Kova compiler (`compiler/verify/` and
`compiler/driver_verify.kova`), consuming real typechecked `TypedHir` + `HirContract`
directly in pure Kova and emitting deterministic `QF_BV` / `QF_ABV` SMT-LIB2 scripts for Z3:

```sh
kova verify [--json] [--emit-smt2 <dir>] [--solver <path>] [--timeout-ms <ms>] [--fn <name>] <file|dir>
```

## Retained Parity Gate

`tools/fv_verify/e1_four_way_parity.py` (tested by `tests/test_kov1692_e1_four_way_parity.py`)
remains active in CI as the E1 four-consumer semantic parity suite. All other offline
regex/Lean4 scripts in this directory are frozen for legacy test compatibility only and
must not receive new features.
