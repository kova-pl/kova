# Archived Offline Lean 4 Proof Stubs (`tools/fv_verify/lean4/`)

> **DEPRECATED / ARCHIVED**: These standalone `.lean` files are offline proof stubs
> disconnected from the Kova compiler's real `TypedHir` and are not checked by `kova verify`.

Use the native in-compiler `kova verify` subcommand (`compiler/verify/` + `compiler/driver_verify.kova`),
which verifies real Kova contracts directly from compiler `TypedHir` using Z3 (`QF_BV`/`QF_ABV`).
Retained temporarily only so legacy Python unit tests referencing these files remain green.
