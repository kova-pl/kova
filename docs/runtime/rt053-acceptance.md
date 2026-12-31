# RT053 native runtime acceptance

**The native suites passed. Performance certification failed.** At the
calibrated 70% load point, p99.9 internal return exceeded 1 ms for both
MPMC and timers at every worker count. The historical L0 throughput ratio
also fell below 97% in each short run.

[Machine-readable results](rt053-apple-m2-max.json) include all 35 calibration
trials, 32 measured processes, per-run nearest-rank p50, p99 and p99.9,
CPU windows and 144 gate results. The runner returned exit code 1 with
104 failed checks, including missing measurement conditions. A passing
individual numeric comparison in this file cannot establish a release gate.

## Verification

Apple M2 Max, 12 physical cores, macOS 27.0.1 (26A434), arm64, Apple Clang
21.0.0, Ninja Release, prebuilt Stage-1. Tests used runtime test hooks.
Benchmark builds disabled them. The machine had no affinity or workload
isolation. No Stage-1 link was needed.

| Suite | Passed | Failed | Skipped |
| --- | ---: | ---: | ---: |
| Normal | 31 | 0 | 0 |
| ASan + UBSan | 31 | 0 | 0 |
| TSan | 31 | 0 | 0 |

Each suite comprises 27 slice cases and four existing regressions.
Fairness, integration and shutdown each passed ten further consecutive
TSan runs. Removing direct-slot service in an isolated build tripped the
precise sleeper's bounded-turn assertion. Reverting deque service in a
second build tripped the forced-ingress test. A local PAL override that
reported millisecond precision passed shutdown and integration. Native
MSVC and non-Apple platforms remain unverified.

Both sanitizer manifests report incomplete mixed-language coverage.
The C tests and native providers were instrumented. Coverage of generated
Kova objects and the reused core archive remains unverified. The native
mail wrapper annotates publication and receipt for TSan across the
generated consumer.

The Stage-1 boundary audit passed. The C++ guard counted 15,143 lines
against 15,466. On this host, `nm -gU` found no duplicate globals in
`libkova_rt_sys.a`. The normal, sanitizer and benchmark runtime archive
pairs had zero duplicate strong definitions. Generated Kova helpers use
coalescible weak definitions and ASan emits a common registration symbol.

The Herd7 runner validated 34 projections, including the weakened controls.
The shutdown control relaxes the drain load while retaining the registration
guard and reference RMWs. Herd7 was unavailable. **Zero observations were
verified.** The manifest check exited 77.

## Open-loop results

An independent producer issues consecutive event IDs to a capacity-64
MPMC channel at absolute times `start + floor(id × 10^9 / rate)`. Late
offers keep their original schedule. The channel workload runs one
receiver and ten continuously runnable CPU tasks per worker. The timer
workload uses 16 receivers per worker, capped at 128, with the same CPU
pressure. Each accepted timer request parks its receiver until 250 µs
after receipt. The raw deadline therefore excludes queueing before the
sleep. The JSON also reports scheduled arrival to receipt and to timer
resumption, which include producer delay and queueing.

Each worker count and workload has its own capacity estimate. A sustainable
trial completed at least 99% of offers within the probe window. The runner
searched for an overloaded rate no more than 25% above a sustainable rate,
then offered 70% of that sustainable rate. This operational definition
estimates throughput from one-second probes. It does not measure CPU
utilization. The short probes were sensitive to host load.

The table uses microseconds. The channel columns cover the interactive
workload. The timer columns cover the separate timer workload. Internal
return is T7 minus T1. Channel settlement to resume starts at the winning
Wait Core transition T2. Timer lateness ends at continuation resumption T7.
The observer reads completed samples before recycling. Immediate buffered
receives contribute to external latency and throughput only.

| Workers | Channel/s | Timer/s | Channel internal p99 / p99.9 | Channel T7−T2 p99.9 | Timer internal p99 / p99.9 | Timer T7−deadline p99.9 |
| ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 1 | 49,000 | 28,000 | 171 / 1,133 | 1,132 | 786 / 2,483 | 4,983 |
| 2 | 21,000 | 24,500 | 382 / 1,903 | 1,903 | 1,491 / 3,231 | 3,830 |
| 4 | 8,750 | 24,500 | 1,238 / 3,925 | 3,925 | 3,474 / 6,175 | 6,890 |
| 8 | 42,000 | 12,250 | 1,708 / 3,720 | 3,720 | 1,314 / 3,382 | 5,711 |

Of 630,000 measured offers, 50,517 were at least one period late and
11,942 sends were rejected. All 264,430 accepted timer requests produced
resumed samples. There were zero early timers, precise capacity fallbacks,
clock errors or dropped samples in the measured runs. Each latency run
had fewer than 100,000 resumed samples. The JSON retains rejection and
producer-lateness counts separately. Percentiles describe accepted work.

## CPU fairness and throughput

CPU actors execute 4,096 dependent unsigned multiply-adds and yield.
A window receives the thread CPU time spent inside each batch that
started in that second. Weighted Jain uses group CPU divided by configured
weight before computing the index. The priority run uses high, normal
and background lanes within one group. Share error is the largest
relative deviation from the target over the measured interval.

| Workers | Median weighted Jain 1:2:4 | Worst group error | Worst priority 4:3:1 error | L1 reduction vs L0 | Candidate / pinned L0 |
| ---: | ---: | ---: | ---: | ---: | ---: |
| 1 | 0.9999987 | 0.19% | 1.26% | 12.22% | 96.45% |
| 2 | 0.9999961 | 0.40% | 1.90% | 39.05% | 96.29% |
| 4 | 0.9999874 | 0.47% | 2.13% | 73.45% | 91.75% |
| 8 | 0.9999786 | 0.46% | 1.62% | 85.55% | 86.52% |

Group and priority shares stayed within ±5% during these three-second
intervals. The required continuous 30-second fairness measurement remains
open. Same-build L0 and L1 compare unmanaged and managed batches including
two CPU clock reads. The separate historical comparison links identical
`rt053_l0.c` probes without those reads against `57ce2fa88` and
`5544d1101`. The short comparisons show substantial multiworker throughput
loss. One observation per configuration cannot estimate run-to-run variance.

## Scope and reproduction

The scoped certification checks require ten seconds of warmup, 60 seconds
of measurement, seven independent repetitions, at least 100,000 resumed
samples per latency run at calibrated 70% load, and a matched historical
pair. The runner checks each run's tails, reporting the worst alongside
the limit. It tests 150 µs at p99 and 500 µs at p99.9 for MPMC and timers,
and strict sub-millisecond p99.9 internal return and deadline-to-resume.
It also checks sample integrity and CPU pressure. Full RFC 053 certification
requires additional evidence for compact channels, FD, offload, TPC, overload
progress, metering, allocations and the remaining scheduler workloads.

The recorded run used one repetition, one second of warmup and three
measured seconds. To reproduce it on macOS, set `b` outside the checkout
and `KOVA_STAGE1_COMPILER` to a compatible prebuilt compiler. Run from the
candidate source tree.

```sh
export KOVA_CGU_JOBS=2
python3 -B scripts/verify_rt053.py --build-dir "$b" --compiler "$KOVA_STAGE1_COMPILER"
python3 -B tests/herd7/rt053/run.py --all --require-positive-controls
python3 -B -m unittest tests/tooling/test_bench_rt053.py

configure_runtime() {
  cmake -S "$1" -B "$2" -G Ninja -DCMAKE_BUILD_TYPE=Release \
    -DKEEL_PREBUILT_STAGE1_COMPILER="$KOVA_STAGE1_COMPILER" \
    -DLLVM_DIR=/opt/homebrew/opt/llvm@23/lib/cmake/llvm \
    -DLLD_DIR=/opt/homebrew/opt/lld@23/lib/cmake/lld "${@:3}"
}
configure_runtime . "$b/bench" -DKOVA_RT053_TESTS=ON -DKOVA_RT053_TEST_HOOKS=OFF \
  -DKEEL_PREBUILT_RUNTIME_CORE_DIR="$b/normal"
cmake --build "$b/bench" -j6 --target rt053_bench
mkdir -p "$b/pinned-src"
git archive 57ce2fa88 | tar -x -C "$b/pinned-src"
configure_runtime "$b/pinned-src" "$b/pinned"
cmake --build "$b/pinned" -j6 --target kova_rt kova_rt_core

build_l0_probe() {
  cc -O3 -DNDEBUG -std=gnu11 "-DRT053_REVISION=\"$3\"" -I"$2/runtime/abi/include" \
    benchmarks/runtime/rt053_l0.c "$1"/libkova_{rt,rt_core,rt,crypto_rt}.a -o "$1/rt053_l0"
}
build_l0_probe "$b/pinned" "$b/pinned-src" 57ce2fa88
build_l0_probe "$b/bench" . "$(git rev-parse --short HEAD)"
python3 -B scripts/bench_rt053.py run --binary "$b/bench/rt053_bench" \
  --workers 1,2,4,8 --warmup-seconds 1 --seconds 3 --probe-seconds 1 \
  --repetitions 1 --loads 70 --timer-us 250 --pinned-l0 "$b/pinned/rt053_l0" \
  --candidate-l0 "$b/bench/rt053_l0" --certify --output "$b/result.json"
```

Use `--warmup-seconds 10 --seconds 60 --repetitions 7` for reference
durations. The runner accepts `--loads 25,50,70,90,110` and
`--timer-us 50,100,250,500,1500,5000`. The `calibrate` action saves
the brackets for replay with `run --calibration FILE`. Unbracketed
workloads fall back to a fixed rate with `load_pct` zero and fail the
calibration check.
