# KOV-2017 — Inferred facts vs public effect promises

This directory contains a standalone Kova corpus for the KOV-2017 regression
suite. It does not modify the compiler or stdlib. Each `before/` and `after/`
tree is checked and diffed through `kova check --emit-analysis=...` and
`kova diff effects` by `tests/cli/test_inferred_vs_public_effect_promises.py`.

The fixture split is deliberate:

- `same_pkg`: impl-only allocation/suspension changes with unchanged public
  declarations.
- `independent_consumer`: a separate consumer sees provider facts while the
  provider public declaration stays fixed.
- `dynamic_dispatch`: static and `dyn` calls are compared; unconstrained
  dispatch remains in the `unknown` bucket.
- `ffi`: unknown external calls stay unknown; the manifest allowlist is
  reported as a separate trusted-FFI delta.
- `r22`: transaction, lock-order, UI policy, and committed-capability stand-ins
  must add zero effect bits.

The executable Python suite is the source of truth. `expected_summary.json` is
structured evidence for reviewers and the KOV-2122 handoff.
