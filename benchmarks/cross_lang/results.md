# Keel cross-language benchmark

Apple M2 Max · 12 logical CPUs · 64 GiB RAM · macOS 27.0.1 (26A434)
One warmup and 3 measured rounds per row. Tables show medians of per-round measurements.

- Keel compiler SHA-256 `035901e7da303e3deb0176678c17b4b8c68c0adefb94c12902297c397b76186c`
- Keel runtime archive SHA-256 `fd6aad8b835bb34f675f687946003f27891f7e360abc38646914eefdb8e4a84c`
- Keel std snapshot `e8a048942ed48d9c9be360899822c739efd1afe8` · HTTP adapter `native`
- go version go1.27.3 darwin/arm64 · rustc 1.96.1 (31fca3adb 2026-06-26) · Apple clang version 21.0.0 (clang-2100.1.1.101)

## B1 · Four-worker MPMC fan-in

| Profile | Transfers/s | Wall ms | Peak RSS MiB |
| --- | ---: | ---: | ---: |
| Keel -O3 | 1,979,336 | 50.52 | 2.23 |
| Go | 8,693,857 | 11.50 | 4.64 |
| Rust release | 5,579,099 | 17.92 | 1.98 |
| Apple Clang -O3 | 7,708,862 | 12.97 | 1.70 |

## B2 · Retained-heap request latency

| Profile | P50 µs | P99 µs | P99.9 µs | Max µs | Peak RSS MiB | Go GC cycles |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Keel -O3 | 24.00 | 35.00 | 83.00 | 159.00 | 259.61 | — |
| Go | 14.79 | 26.62 | 74.58 | 200.62 | 616.34 | 4 |
| Rust release | 15.46 | 22.00 | 57.08 | 133.88 | 259.91 | — |
| Apple Clang -O3 | 19.00 | 28.21 | 68.92 | 184.96 | 259.20 | — |

## B3 · HTTP/1.1 keep-alive

| Profile | Connections | QPS | P50 µs | P99 µs | P99.9 µs | Errors | Server RSS MiB |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Keel -O3 | 32 | 56,432 | 486.42 | 1605.46 | 4017.25 | 0 | 5.23 |
| Go | 32 | 71,413 | 389.17 | 1311.33 | 1648.88 | 0 | 19.38 |
| Rust release | 32 | 74,876 | 395.00 | 1113.38 | 1298.21 | 0 | 2.97 |
| Apple Clang -O3 | 32 | 74,738 | 394.42 | 1101.00 | 1269.54 | 0 | 2.83 |
| Keel -O3 | 64 | 48,754 | 1073.08 | 4196.12 | 14632.42 | 0 | 8.33 |
| Go | 64 | 76,128 | 723.83 | 2314.96 | 2688.67 | 0 | 20.05 |
| Rust release | 64 | 76,526 | 786.33 | 1872.79 | 2162.62 | 0 | 3.83 |
| Apple Clang -O3 | 64 | 76,525 | 785.88 | 1843.79 | 2263.79 | 0 | 3.91 |

## B4 · Scalar SHA-256, BLAKE3 and Thompson NFA

| Profile | Wall ms | Peak RSS MiB |
| --- | ---: | ---: |
| Keel -O3 | 8.35 | 1.77 |
| Go | 11.78 | 4.30 |
| Rust release | 3.20 | 1.83 |
| Apple Clang -O3 | 3.37 | 1.66 |

## B5 · Dispatch and iteration

| Profile | Dynamic ms | Direct ms | Generator ms | Plain ms | Context ms | Peak RSS MiB |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Keel -O0 | 51.90 | 57.42 | 52.70 | 47.91 | 59.38 | 1.86 |
| Keel -O3 | 10.29 | 12.15 | 8.97 | 10.44 | 28.81 | 1.81 |
| Go | 10.44 | 10.65 | 10.67 | 10.75 | — | 4.33 |
| Rust release | 10.37 | 9.08 | 8.84 | 9.21 | — | 1.83 |
| Apple Clang -O3 | 11.57 | 8.87 | 9.23 | 9.05 | — | 1.66 |

## B6 · Cold compile of the B4+B2 program

| Profile | Compile ms | Stripped KiB | SLOC |
| --- | ---: | ---: | ---: |
| Keel -O0 | 95.54 | 331.57 | 362 |
| Keel -O3 | 272.47 | 234.76 | 362 |
| Go | 2,124.86 | 2,308.62 | 307 |
| Rust release | 260.97 | 398.89 | 347 |
| Apple Clang -O3 | 142.42 | 33.32 | 256 |
| Rust debug | 274.12 | 449.50 | 347 |

All measured rounds and warmups passed the workload checks. The JSON report contains individual rounds and the exact toolchain and host metadata.
