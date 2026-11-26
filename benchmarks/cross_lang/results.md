# Keel cross-language benchmark baseline

Apple M2 Max · 12 logical CPUs · 64 GiB RAM · macOS 27.0.1 (26A434)
One warmup and 3 measured rounds per row. Tables show medians of per-round measurements.

- Keel compiler SHA-256 `4cdcf1212bb726a435129433e18dadff3e1c9593813df7eb512eeae2b9b7348a`
- Keel runtime archive SHA-256 `8c53bf5b68f754790279926977d0ba8e40f104830b1f5995e711e20e67defee6`
- Keel std snapshot `b30d50693d7bbc4113b3f8dc5d0576cb340fa377` · HTTP adapter `legacy`
- go version go1.27.3 darwin/arm64 · rustc 1.96.1 (31fca3adb 2026-06-26) · Apple clang version 21.0.0 (clang-2100.1.1.101)

## B1 · Four-worker MPMC fan-in

| Profile | Transfers/s | Wall ms | Peak RSS MiB |
| --- | ---: | ---: | ---: |
| Keel -O3 | 2,137,072 | 46.79 | 2.27 |
| Go | 8,671,585 | 11.53 | 4.67 |
| Rust release | 6,470,241 | 15.46 | 1.98 |
| Apple Clang -O3 | 8,670,332 | 11.53 | 1.70 |

## B2 · Retained-heap request latency

| Profile | P50 µs | P99 µs | P99.9 µs | Max µs | Peak RSS MiB | Go GC cycles |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Keel -O3 | 148.00 | 227.00 | 295.00 | 801.00 | 261.03 | — |
| Go | 14.12 | 26.17 | 77.42 | 253.25 | 626.69 | 4 |
| Rust release | 14.21 | 22.21 | 54.58 | 134.38 | 259.89 | — |
| Apple Clang -O3 | 17.88 | 27.17 | 63.12 | 158.33 | 259.22 | — |

## B3 · HTTP/1.1 keep-alive

| Profile | Connections | QPS | P50 µs | P99 µs | P99.9 µs | Errors | Server RSS MiB |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Keel -O3 | 32 | 15,355 | 614.62 | 25362.29 | 44951.50 | 0 | 12.41 |
| Go | 32 | 71,605 | 389.71 | 1232.50 | 1529.83 | 0 | 19.44 |
| Rust release | 32 | 76,318 | 388.67 | 1063.42 | 1247.67 | 0 | 2.94 |
| Keel -O3 | 64 | 3,268 | 1792.54 | 164030.71 | 230940.62 | 0 | 14.88 |
| Go | 64 | 77,778 | 730.25 | 2072.21 | 2634.04 | 0 | 19.48 |
| Rust release | 64 | 78,379 | 766.96 | 1803.21 | 2074.17 | 0 | 3.81 |

## B4 · Scalar SHA-256, BLAKE3 and Thompson NFA

| Profile | Wall ms | Peak RSS MiB |
| --- | ---: | ---: |
| Keel -O3 | 7.74 | 1.80 |
| Go | 11.74 | 4.38 |
| Rust release | 3.07 | 1.83 |
| Apple Clang -O3 | 3.15 | 1.66 |

## B5 · Dispatch and iteration

| Profile | Dynamic ms | Direct ms | Generator ms | Plain ms | Context ms | Peak RSS MiB |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Keel -O0 | 48.75 | 53.20 | 50.36 | 45.08 | 58.18 | 1.83 |
| Keel -O3 | 9.83 | 11.64 | 8.41 | 9.79 | 28.02 | 1.80 |
| Go | 10.33 | 9.87 | 9.87 | 9.98 | — | 4.39 |
| Rust release | 9.96 | 8.45 | 8.45 | 8.43 | — | 1.83 |
| Apple Clang -O3 | 10.54 | 8.46 | 8.43 | 8.37 | — | 1.66 |

## B6 · Cold compile of the B4+B2 program

| Profile | Compile ms | Stripped KiB | SLOC |
| --- | ---: | ---: | ---: |
| Keel -O0 | 83.74 | 330.10 | 362 |
| Keel -O3 | 252.79 | 217.16 | 362 |
| Go | 1,928.69 | 2,308.62 | 307 |
| Rust release | 239.61 | 398.89 | 347 |
| Apple Clang -O3 | 132.99 | 33.32 | 256 |
| Rust debug | 248.69 | 449.50 | 347 |

All measured rounds and warmups passed the workload checks. The JSON report contains individual rounds and the exact toolchain and host metadata.
