# RT053 native runtime acceptance

**Native correctness passed on this host. Release certification remains open.**
The median run exceeded 1 ms at p99.9 for both channel return and timer firing
error. The fixed-rate run did not calibrate 70% utilization. Herd7 was unavailable.

## Verification

Apple M2 Max, macOS 27.0.1 (26A434), arm64, Apple Clang 21.0.0.
Release builds used Ninja and a prebuilt Stage-1 compiler. Tests enabled
`KOVA_RT053_TEST_HOOKS`. The measured benchmark disabled it.

| Suite | Passed | Failed | Skipped |
| --- | ---: | ---: | ---: |
| Normal | 31 | 0 | 0 |
| ASan + UBSan | 31 | 0 | 0 |
| TSan | 31 | 0 | 0 |

These are 27 slice cases and four existing runtime regressions per configuration.
The integration and shutdown tests also passed ten consecutive TSan repetitions
each during development. The normal `libkova_rt_sys.a` had zero duplicate
defined global symbols according to `nm -gU`.

The sanitizer builds recompiled the native C runtime and instrumented the C
tests. Generated Kova objects and the reused runtime core archive have unverified
coverage. The native mail wrapper annotates each node's publication and receipt
for TSan across the generated consumer. These runs cannot certify the entire
mixed-language runtime or establish leak freedom on every path. Android and
Wasm were not built.

The Herd7 manifest covers 17 ordered models and 17 positive controls in S1–S8.
S0 covers ABI checks. Local validation checked all 18 source files and generated
16 additional weakened variants. **Zero observations were verified.** Strict
mode failed because no herd7 executable was present on PATH, in Homebrew, or in
a local opam switch.

## Open-loop measurements

[Per-run results and summary statistics](rt053-apple-m2-max.json) record seven
fresh processes per workload. Each used one worker, a one-second warmup and six
measured seconds. There was no CPU affinity or host isolation. The table shows
the median of seven nearest-rank run quantiles in microseconds. The last column
is the median absolute deviation of the seven p99.9 values.

| Interval | p50 | p99 | p99.9 | p99.9 MAD |
| --- | ---: | ---: | ---: | ---: |
| Producer lateness | 0 | 55 | 4,051 | 2,901 |
| Channel issue to receive | 6 | 112 | 2,345 | 2,229 |
| Scheduled arrival to receive | 6 | 308 | 9,511 | 5,952 |
| Precise timer firing after deadline | 3 | 443 | 2,352 | 2,231 |

A dedicated thread scheduled 20,000 arrivals per second at absolute 50 µs
intervals. It issued every event, catching up after delays without waiting for
responses. Each event offered an ID to a capacity-64 MPMC channel and armed
a separate remote precise timer for 250 µs after the arm timestamp. Ten
continuously runnable cooperative CPU tasks competed with one managed receiver.
Each hog recorded CPU work in every measured second.

- Of 840,000 arrivals, 18,691 were issued at least one period late.
- The channel accepted and delivered 835,307 events and rejected 4,693.
  Latency quantiles include successful deliveries only. They include both
  immediate buffered receives and parked-task resumes.
- All 840,000 timers fired, with zero rejections and zero early firings.
  The endpoint is the worker callback, before any subsequent task resume.

The issue timestamp precedes the send. This is an externally observed return
interval. It does not directly measure the internal T1–T7 histogram. The
scheduled-arrival interval also includes producer lateness. Channel p99.9
varied from 116 to 10,065 µs and timer p99.9 from 121 to 17,474 µs. This
variation and the channel rejections limit conclusions about steady-state
tails. The broader RFC workload, load sweep, and 60-second reference protocol
remain unmeasured.

## CPU fairness and throughput

For a saturated comparison the receiver was replaced with an equally runnable
probe alongside the ten hogs. Each turn performed 4,096 dependent unsigned
multiply-adds and yielded. A batch was assigned to its start window. The L1
run used eleven equal-weight sibling groups. Jain's index uses each actor's
measured thread CPU time inside the batches, excluding scheduler time.
Across 42 one-second windows its median was **0.9999995515**, with a minimum
of **0.999998994** and a maximum of **0.999999695**. These were seven separate
six-second intervals. A continuous 30-second fairness trial remains open.

| Same-build path | Median batches/s | MAD batches/s |
| --- | ---: | ---: |
| L0 unmanaged | 191,711.333 | 4,278.000 |
| L1 managed | 163,113.667 | 5,839.667 |

The throughput reduction was **14.917%**, computed as 100 × (1 − L1/L0) from
the medians. The order alternated between repetitions. This comparison uses
the same runtime binary and work in both paths. It provides no historical
regression measurement against revision `57ce2fa88`.

Initial smoke runs failed the interference check. A permanently runnable
managed task could prevent queued peers from getting their first poll. The
L1 smoke run then had Jain's index 0.090909091. The scheduler now checks the
oldest deque entry periodically before selecting managed work. The new
`rt053_fair` regression failed before that change and passed in all three
configurations afterward. The tables use the corrected scheduler.

## Reproduction

Set `KOVA_STAGE1_COMPILER` to the prebuilt compiler and provide the LLVM and
LLD CMake package paths for the local installation. Run from the checkout root.

```sh
b=/tmp/bld-rt-s8
export KOVA_CGU_JOBS=2
python3 -B scripts/verify_rt053.py --build-dir "$b"
cmake -S . -B "$b/bench" -G Ninja -DCMAKE_BUILD_TYPE=Release \
  -DKOVA_RT053_TESTS=ON -DKOVA_RT053_TEST_HOOKS=OFF \
  -DKEEL_PREBUILT_STAGE1_COMPILER="$KOVA_STAGE1_COMPILER" \
  -DKEEL_PREBUILT_RUNTIME_CORE_DIR="$b/normal" \
  -DLLVM_DIR=/opt/homebrew/opt/llvm@23/lib/cmake/llvm \
  -DLLD_DIR=/opt/homebrew/opt/lld@23/lib/cmake/lld
cmake --build "$b/bench" -j 6 --target rt053_bench
python3 -B scripts/bench_rt053.py run --binary "$b/bench/rt053_bench" \
  --output "$b/results.json"
python3 -B tests/herd7/rt053/run.py --all --require-herd7 --require-positive-controls
```

Use `--require-herd7` on the verifier to make missing Herd7 fatal for automation.
