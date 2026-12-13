# Runtime PAL and C/ASM baseline

`runtime/native/kova_pal.h` sketches a thin OS boundary for a future pure-Kova
runtime. It declares 15 `kova_pal_*` operations using scalar values, buffers,
opaque handles and a thread entry callback. No runtime-private structure or
field offset is part of the interface. Each operation is `@no_suspend`: it
cannot suspend a Kova task, but may block its native thread. The header is a
proposal only; implementations, stable flag values, error conventions,
resource ownership, timeout semantics, and platform availability are not yet
specified. Callers must not depend on it until those details are defined and
implemented. OS resources must not be confused with Kova object addresses.

## Physical LOC snapshot

Run `python3 -B scripts/check_c_runtime_loc.py`. Counts include blank lines and
comments and count each source file once, including platform alternatives even
when a given build does not compile them. Test files are excluded. Implementation
includes `.c`, `.inc`, and `.S` under `runtime/native`, `runtime/obs`,
`runtime/mem`, `runtime/arch`, and `bootstrap`; private headers and public ABI
headers are separate. The combined `--max-lines` budget includes all three
categories, preserving the previous header coverage while expanding the scope.

| Category | Files | Physical lines |
| --- | ---: | ---: |
| Implementation: runtime/native and runtime/obs | 52 | 35,333 |
| Implementation: runtime/mem (including gc_pal.c) | 1 | 151 |
| Implementation: runtime/arch | 4 | 337 |
| Implementation: bootstrap | 3 | 145 |
| **Implementation total** | **60** | **35,966** |
| Private headers | 22 | 1,962 |
| Public ABI headers | 28 | 5,530 |
| **Combined runtime LOC** | **110** | **43,458** |

This is a snapshot, not a newly enforced numeric cap. To ratchet a future
change, compare the same categories and use `--max-lines 43458` for the combined
baseline. The C++ guard is independent: at this snapshot its bridge is 2,076
physical lines against the existing 2,500-line limit.
