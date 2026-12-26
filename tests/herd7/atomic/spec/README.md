# KOV-1940 AArch64 atomic litmus specs

This directory contains handwritten AArch64 litmus models for
`std/sync/atomic/atomic.kova`. It is deliberately outside the production
compiler, stdlib, and runtime trees.

## Evidence boundary

`cases.json` is the independent, model-derived specification. Each row states
the instruction pattern, verdict, condition, and the Arm memory-model reason
for the verdict. The expected verdicts were written from Arm rules and the
instruction pseudocode, not by running a machine and copying observed states.

`hw-evidence.json` is reserved for separately collected hardware data. It is
not produced by CI and cannot change a spec verdict. Likewise, an optional
`herd7` execution is a model check, not hardware evidence.

## Mapping to Kova

- `load(.Relaxed)` maps to `LDR`; `load(.Acquire)` maps to `LDAR`.
- `store(.Relaxed)` maps to `STR`; `store(.Release)` maps to `STLR`.
- `compare_exchange(..., success, failure)` uses the success order for the
  conditional exchange and the failure order for the mismatch load. A failed
  compare is not a successful write/release.
- The AArch64 `CAS` family is the litmus analogue: `CAS` is relaxed,
  `CASA` has acquire behavior (when the destination is non-`ZR`),
  `CASL` has release behavior on a successful store, and `CASAL` combines
  both.

## Reproduction

From the repository root:

```powershell
python tests/herd7/atomic/test_herd7_atomic_litmus.py
```

The test validates all committed `.litmus` files, the independent spec, and
the stable Kova mapping without requiring `herd7`. If `herd7` is available, it
can be used as an additional execution check:

```powershell
herd7 tests/herd7/atomic/litmus/mp/MP+rel+acq.litmus
```

The test also accepts a mock runner for CI/parser testing, so no test depends
on an installed herd7 binary.
