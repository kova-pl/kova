# Keel cross-language benchmark

Apple M2 Max · 12 logical CPUs · 64 GiB RAM · macOS 27.0.1 (26A434)
One warmup and 3 measured rounds per row. Tables show medians of per-round measurements.

- Keel compiler SHA-256 `a749a4d8cc575eddb4e202a1b0a3c665577b96e12026a70da807c2305d6ce317`
- Keel runtime archive SHA-256 `3d489a74f59f40b329dd718ce5736cad8e0775065d3d6ed347531e396d84ca55`
- Keel std snapshot `8de838c0fdb4e10f141911d39554b38114935ae5` · HTTP adapter `native`
- go version go1.27.3 darwin/arm64 · rustc 1.96.1 (31fca3adb 2026-06-26) · Apple clang version 21.0.0 (clang-2100.1.1.101)

## B1 · Four-worker MPMC fan-in

| Profile | Transfers/s | Wall ms | Peak RSS MiB |
| --- | ---: | ---: | ---: |
| Keel -O3 | 4,290,004 | 23.31 | 2.17 |
| Go | 8,838,509 | 11.31 | 4.69 |
| Rust release | 6,367,078 | 15.71 | 1.98 |
| Apple Clang -O3 | 8,249,067 | 12.12 | 1.70 |

## B2 · Retained-heap request latency

| Profile | P50 µs | P99 µs | P99.9 µs | Max µs | Peak RSS MiB | Go GC cycles |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Keel -O3 | 18.00 | 26.00 | 32.00 | 142.00 | 259.48 | — |
| Go | 14.00 | 22.00 | 45.38 | 155.58 | 619.66 | 4 |
| Rust release | 14.17 | 19.75 | 24.46 | 92.33 | 259.89 | — |
| Apple Clang -O3 | 17.92 | 24.79 | 29.17 | 83.04 | 259.23 | — |

## B3 · HTTP/1.1 keep-alive

| Profile | Connections | QPS | P50 µs | P99 µs | P99.9 µs | Errors | Server RSS MiB |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Keel -O3 | 32 | 62,835 | 433.67 | 1461.54 | 1897.42 | 0 | 5.75 |
| Go | 32 | 70,154 | 399.42 | 1277.04 | 1550.29 | 0 | 19.45 |
| Rust release | 32 | 75,741 | 387.29 | 1058.04 | 1277.46 | 0 | 2.95 |
| Apple Clang -O3 | 32 | 75,272 | 390.42 | 1058.21 | 1231.21 | 0 | 2.81 |
| Keel -O3 | 64 | 58,922 | 904.71 | 2939.92 | 3921.58 | 0 | 9.38 |
| Go | 64 | 76,432 | 749.62 | 2080.79 | 2425.75 | 0 | 19.73 |
| Rust release | 64 | 78,139 | 767.71 | 1744.12 | 2058.50 | 0 | 3.81 |
| Apple Clang -O3 | 64 | 78,236 | 768.25 | 1770.42 | 2058.25 | 0 | 3.91 |

## B4 · Scalar SHA-256, BLAKE3 and Thompson NFA

| Profile | Wall ms | Peak RSS MiB |
| --- | ---: | ---: |
| Keel -O3 | 3.94 | 1.77 |
| Go | 11.59 | 4.34 |
| Rust release | 3.03 | 1.83 |
| Apple Clang -O3 | 3.06 | 1.66 |

## B5 · Dispatch and iteration

| Profile | Dynamic ms | Direct ms | Generator ms | Plain ms | Context ms | Peak RSS MiB |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Keel -O0 | 49.54 | 53.62 | 49.17 | 44.71 | 56.37 | 1.84 |
| Keel -O3 | 11.71 | 8.50 | 8.40 | 8.39 | 9.92 | 1.83 |
| Go | 10.02 | 9.88 | 9.84 | 9.82 | — | 4.33 |
| Rust release | 9.87 | 8.45 | 8.48 | 8.44 | — | 1.83 |
| Apple Clang -O3 | 10.49 | 8.67 | 9.04 | 8.61 | — | 1.66 |

## B6 · Cold compile of the B4+B2 program

| Profile | Compile ms | Stripped KiB | SLOC |
| --- | ---: | ---: | ---: |
| Keel -O0 | 84.48 | 348.40 | 362 |
| Keel -O3 | 238.54 | 235.48 | 362 |
| Go | 1,862.85 | 2,308.62 | 307 |
| Rust release | 236.60 | 398.89 | 347 |
| Apple Clang -O3 | 128.90 | 33.32 | 256 |
| Rust debug | 243.87 | 449.50 | 347 |

All measured rounds and warmups passed the workload checks. The JSON report contains individual rounds and the exact toolchain and host metadata.
