# Keel cross-language benchmark

Apple M2 Max · 12 logical CPUs · 64 GiB RAM · macOS 27.0.1 (26A434)
One warmup and 3 measured rounds per row. Tables show medians of per-round measurements.

- Keel compiler SHA-256 `0819cf452367bea6958880ccb4070a86a702693c7ad4b5687c2e526f6ad03a6d`
- Keel runtime archive SHA-256 `9788941ead4a97d7d38d343dccbe2470ca5d31b9d5eb977e288ce1359b26717c`
- Keel std snapshot `201c1a39d524762c3678a51cf5ea3d38d7e38de2` · HTTP adapter `native`
- go version go1.27.3 darwin/arm64 · rustc 1.96.1 (31fca3adb 2026-06-26) · Apple clang version 21.0.0 (clang-2100.1.1.101)

## B1 · Four-worker MPMC fan-in

| Profile | Transfers/s | Wall ms | Peak RSS MiB |
| --- | ---: | ---: | ---: |
| Keel -O3 | 1,429,368 | 69.96 | 2.23 |
| Go | 6,634,049 | 15.07 | 4.70 |
| Rust release | 3,259,714 | 30.68 | 1.98 |
| Apple Clang -O3 | 4,956,415 | 20.18 | 1.70 |

## B2 · Retained-heap request latency

| Profile | P50 µs | P99 µs | P99.9 µs | Max µs | Peak RSS MiB | Go GC cycles |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Keel -O3 | 25.00 | 43.00 | 122.00 | 279.00 | 259.61 | — |
| Go | 15.33 | 29.92 | 76.67 | 276.62 | 616.95 | 3 |
| Rust release | 16.08 | 32.33 | 85.50 | 1840.42 | 259.91 | — |
| Apple Clang -O3 | 19.88 | 28.58 | 73.33 | 197.75 | 259.23 | — |

## B3 · HTTP/1.1 keep-alive

| Profile | Connections | QPS | P50 µs | P99 µs | P99.9 µs | Errors | Server RSS MiB |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Keel -O3 | 32 | 50,803 | 540.08 | 1757.58 | 2627.54 | 0 | 5.23 |
| Go | 32 | 62,827 | 425.62 | 1514.75 | 2099.96 | 0 | 19.59 |
| Rust release | 32 | 69,123 | 418.00 | 1284.96 | 1600.00 | 0 | 2.97 |
| Apple Clang -O3 | 32 | 72,069 | 404.88 | 1129.29 | 1343.88 | 0 | 2.81 |
| Keel -O3 | 64 | 45,719 | 1016.42 | 11340.96 | 21173.50 | 0 | 8.36 |
| Go | 64 | 71,270 | 773.79 | 2463.79 | 2975.38 | 0 | 19.73 |
| Rust release | 64 | 75,111 | 801.42 | 1998.00 | 2448.29 | 0 | 3.83 |
| Apple Clang -O3 | 64 | 74,167 | 813.17 | 1942.33 | 2264.88 | 0 | 3.91 |

## B4 · Scalar SHA-256, BLAKE3 and Thompson NFA

| Profile | Wall ms | Peak RSS MiB |
| --- | ---: | ---: |
| Keel -O3 | 8.48 | 1.77 |
| Go | 11.89 | 4.30 |
| Rust release | 3.28 | 1.83 |
| Apple Clang -O3 | 3.33 | 1.66 |

## B5 · Dispatch and iteration

| Profile | Dynamic ms | Direct ms | Generator ms | Plain ms | Context ms | Peak RSS MiB |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Keel -O0 | 53.16 | 59.07 | 53.73 | 49.31 | 61.06 | 1.86 |
| Keel -O3 | 12.82 | 12.57 | 9.23 | 10.69 | 29.27 | 1.83 |
| Go | 10.64 | 10.83 | 10.80 | 10.72 | — | 4.42 |
| Rust release | 10.69 | 9.32 | 9.24 | 9.16 | — | 1.83 |
| Apple Clang -O3 | 11.50 | 9.36 | 9.26 | 9.22 | — | 1.66 |

## B6 · Cold compile of the B4+B2 program

| Profile | Compile ms | Stripped KiB | SLOC |
| --- | ---: | ---: | ---: |
| Keel -O0 | 86.81 | 331.57 | 362 |
| Keel -O3 | 266.71 | 234.76 | 362 |
| Go | 2,076.41 | 2,308.62 | 307 |
| Rust release | 255.41 | 398.89 | 347 |
| Apple Clang -O3 | 140.40 | 33.32 | 256 |
| Rust debug | 270.65 | 449.50 | 347 |

All measured rounds and warmups passed the workload checks. The JSON report contains individual rounds and the exact toolchain and host metadata.
