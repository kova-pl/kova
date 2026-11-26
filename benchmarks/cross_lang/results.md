# Keel cross-language benchmark

Apple M2 Max · 12 logical CPUs · 64 GiB RAM · macOS 27.0.1 (26A434)
One warmup and 3 measured rounds per row. Tables show medians of per-round measurements.

- Keel compiler SHA-256 `a749a4d8cc575eddb4e202a1b0a3c665577b96e12026a70da807c2305d6ce317`
- Keel runtime archive SHA-256 `22a97e10f478f85b20da94e97172a12f0990346760fdf5dfd34387ed6d7e8842`
- Keel std snapshot `bf670a2bde46e48361749bd86f12491048a4d240` · HTTP adapter `native`
- go version go1.27.3 darwin/arm64 · rustc 1.96.1 (31fca3adb 2026-06-26) · Apple clang version 21.0.0 (clang-2100.1.1.101)

## B1 · Four-worker MPMC fan-in

| Profile | Transfers/s | Wall ms | Peak RSS MiB |
| --- | ---: | ---: | ---: |
| Keel -O3 | 4,169,099 | 23.99 | 2.16 |
| Go | 8,884,282 | 11.26 | 4.67 |
| Rust release | 6,257,235 | 15.98 | 1.98 |
| Apple Clang -O3 | 8,559,933 | 11.68 | 1.70 |

## B2 · Retained-heap request latency

| Profile | P50 µs | P99 µs | P99.9 µs | Max µs | Peak RSS MiB | Go GC cycles |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Keel -O3 | 18.00 | 27.00 | 46.00 | 128.00 | 259.50 | — |
| Go | 13.88 | 24.00 | 49.00 | 134.17 | 621.61 | 3 |
| Rust release | 14.17 | 21.88 | 40.54 | 105.92 | 259.91 | — |
| Apple Clang -O3 | 17.83 | 25.83 | 44.67 | 123.62 | 259.23 | — |

## B3 · HTTP/1.1 keep-alive

| Profile | Connections | QPS | P50 µs | P99 µs | P99.9 µs | Errors | Server RSS MiB |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Keel -O3 | 32 | 62,806 | 439.62 | 1358.46 | 1713.46 | 0 | 5.73 |
| Go | 32 | 71,023 | 388.25 | 1220.88 | 1435.04 | 0 | 19.50 |
| Rust release | 32 | 76,604 | 383.50 | 1043.50 | 1215.92 | 0 | 2.94 |
| Apple Clang -O3 | 32 | 76,062 | 387.08 | 1026.58 | 1221.46 | 0 | 2.81 |
| Keel -O3 | 64 | 59,134 | 923.79 | 2708.12 | 3556.62 | 0 | 9.38 |
| Go | 64 | 76,280 | 749.71 | 2124.83 | 2593.12 | 0 | 19.59 |
| Rust release | 64 | 78,816 | 763.42 | 1775.08 | 2101.79 | 0 | 3.81 |
| Apple Clang -O3 | 64 | 78,155 | 770.33 | 1703.96 | 1981.62 | 0 | 3.91 |

## B4 · Scalar SHA-256, BLAKE3 and Thompson NFA

| Profile | Wall ms | Peak RSS MiB |
| --- | ---: | ---: |
| Keel -O3 | 3.96 | 1.77 |
| Go | 11.78 | 4.30 |
| Rust release | 3.10 | 1.83 |
| Apple Clang -O3 | 3.05 | 1.66 |

## B5 · Dispatch and iteration

| Profile | Dynamic ms | Direct ms | Generator ms | Plain ms | Context ms | Peak RSS MiB |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Keel -O0 | 48.80 | 53.37 | 48.87 | 44.75 | 56.65 | 1.84 |
| Keel -O3 | 11.77 | 8.38 | 8.35 | 8.31 | 9.90 | 1.83 |
| Go | 9.91 | 9.90 | 9.81 | 9.80 | — | 4.34 |
| Rust release | 9.86 | 8.42 | 8.40 | 8.44 | — | 1.83 |
| Apple Clang -O3 | 10.50 | 8.55 | 8.50 | 8.47 | — | 1.66 |

## B6 · Cold compile of the B4+B2 program

| Profile | Compile ms | Stripped KiB | SLOC |
| --- | ---: | ---: | ---: |
| Keel -O0 | 84.35 | 348.40 | 362 |
| Keel -O3 | 246.04 | 235.48 | 362 |
| Go | 1,874.17 | 2,308.62 | 307 |
| Rust release | 235.79 | 398.89 | 347 |
| Apple Clang -O3 | 129.64 | 33.32 | 256 |
| Rust debug | 246.59 | 449.50 | 347 |

All measured rounds and warmups passed the workload checks. The JSON report contains individual rounds and the exact toolchain and host metadata.
