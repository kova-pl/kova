# v0.4.7 KPIR compile latency and Arena memory

The pre-R1 baseline measured one cold native self-build of `compiler/kova_s1.kova` with `build/kova`
from code checkpoint `ac316bb64` on macOS 27.0.1, Apple M2 Max, 64 GiB RAM, and
LLVM 23.1.6. The input used the default LLVM pipeline at `--opt=0`, with four
CGUs, one CGU job at a time, and frontend and CGU caches disabled.

## End-to-end latency

External wall time was **255.44 s**. The compiler recorded
**255.345637 s**. The rows partition that compiler total.

| Phase | Time in µs |
|---|---:|
| Project resolution, source loading, parsing, comptime, and semantic emission | 14,649,982 |
| LLVM lowering | 5,164,135 |
| LLVM object generation, including bridge work | 166,293,022 |
| LLD linking | 374,094 |
| Remaining driver time, including verification and PIR preparation | 68,864,404 |
| **Compiler total** | **255,345,637** |

The trace reported four in-memory LLVM modules, four CGU misses, and
`kir_deserialize_us=0` with `kir_materialization_skipped=true`. The
frontend still supplies individual forms to the LLVM emitter.

## Memory

The process peaked at **6.72 GiB RSS** (7,218,167,808 bytes) in both
`KOVA_STAGE_MEM_TRACE` and `/usr/bin/time -lp`. The largest sampled active
Arena had **4.59 GiB used** (4,924,669,168 bytes) within
**4.66 GiB of chunks** (5,000,265,728 bytes) at
`pir_default_codegen_finished`. Arena usage is part of the process memory footprint.

## Reproduce

```sh
out=$(mktemp -d "$PWD/build/kpir-perf.XXXXXX")
PATH="/opt/homebrew/opt/llvm/bin:$PATH" \
KOVA_STAGE_MEM_TRACE=1 KOVA_LLVM_IR_TRACE=1 KEEL_NO_CACHE=1 \
KEEL_FRONTEND_CACHE=0 KEEL_CGU_CACHE=0 KEEL_CGU_COUNT=4 KEEL_CGU_JOBS=1 \
KEEL_SOURCE_ROOT="$PWD" KEEL_INSTALLED_ROOT="$PWD" \
KOVA_STD_DIR="$PWD/std" KEEL_STD_DIR="$PWD/std" \
KEEL_RT_LIB="$PWD/build/libkeel_rt.a" KEEL_BACKEND_RSP="$PWD/build/keel_backend_libs.rsp" \
/usr/bin/time -lp build/kova build compiler/kova_s1.kova --opt=0 --self-link \
  --timings --format=json -o "$out/kova" >"$out/trace.log" 2>&1
```

## KOV-1491 R1 measurements

After the R1 fixes at `414384c63`, a cold build of
`examples/multifile_app/main.kova` with the `--opt=0` bootstrap compiler
took **6.00 s** externally and **5.955752 s** in the compiler. This run used
the same host, LLVM version, four CGUs, one CGU job, and disabled caches
as the baseline. To reproduce it with the `--opt=0` bootstrap compiler,
substitute the example path in the command above and omit `--self-link`.
The compiler self-build with this bootstrap hit the 300-second limit
during frontend processing.

| Phase | Time in µs |
|---|---:|
| Project resolution, source loading, parsing, comptime, and semantic emission | 2,179,015 |
| LLVM lowering | 95,696 |
| LLVM object generation, including bridge work | 212,651 |
| LLD linking | 46,260 |
| Remaining driver time, including verification and PIR preparation | 3,422,130 |
| **Compiler total** | **5,955,752** |

The compiler trace reported four CGU misses, `kir_deserialize_us=0`, and
`kir_materialization_skipped=true`. Peak RSS was **174,882,816 bytes** in
`/usr/bin/time -lp` and **172,130,304 bytes** in the compiler trace. At
`pir_default_codegen_finished`, the largest sampled active Arena used
**38,764,016 bytes** within **42,532,864 bytes** of chunks.

`lkp_from_pir` verifies and reconstructs the projection used for codegen
metadata and CGU keys. LLVM instruction lowering still consumes the
individual typed frontend forms. The example measures that pipeline on a
smaller input than the pre-R1 self-build.
