# VT-Next-4 initial Mac baseline • 2026-12-29

**100,000 tasks were simultaneously live** in each of three measured S2
rounds. The largest process peak was 370,802,688 bytes (353.625 MiB).
The median S1 free-running throughput was 266,771 tasks/s. No 500k or 1M
capacity claim follows from this run.

## Provenance

The requested **0.5.1 preview baseline** used the supplied build verbatim.
Its embedded version is `kova 0.5.0 (stage1 self-hosted)`. Version 0.5.1 is
the requested track label. Use the hashes below to identify this build.

- Clean harness revision `b214dc98a23f2e0e9b1fc0cae3b0561c38c1e8ab`
- Preview source checkout `a3ed78b684073a45c0fc6b8c7956693fa8c1e498`, tracked files clean
- Compiler `/private/tmp/wt-kova-next/preview-all-ready/build-mac-rel/kova`, -O3
- Stdlib `/private/tmp/wt-kova-next/preview-all-ready/std`
- Apple M2 Max, arm64, 12 physical and logical cores, 64 GiB RAM, macOS 27.0.1
- OS-managed affinity, soft FD limit 1,048,575, no finite address-space limit
- Apple clang 21.0.0 with -O3, -std=gnu11 and -pthread for M1

| Artifact | SHA-256 |
|---|---|
| kova | `e1be4aed1157a03cfd8001a2f304e8486a4a5555df3472555331c3545bcaa073` |
| libkova_rt.a | `6300ee983c5d763bbcfa6611186e46325d1d7333f7c623f0d9e49ec6db9a2ea7` |
| libkova_rt_core.a | `01d74282895a86bb0a2ce06338a88e499c95259b5af4d61957192df679e9227c` |
| libkova_crypto_rt.a | `b94b45ae608c959d8161308ff4a1d2d635fccffdcc8e21561e28b920909097cc` |

## Verification

With the [documented environment](README.md#run), the two baseline commands were

```sh
python3 -B run.py --preset smoke -o /tmp/vt4-052-501/smoke.json
python3 -B run.py --preset medium --warmups 1 --rounds 3 -o /tmp/vt4-052-501/medium.json
```

| Preset | Successful configurations | Verified measured rounds | Feature skips | Failures |
|---|---:|---:|---:|---:|
| Smoke | 12 | 12 | 8 | 0 |
| Medium | 15 | 45 | 8 | 0 |

Smoke covered 512 operations per task case, and 16 connections × 4 requests
for each protocol. S1 and S2 both completed 512 with checksum 131,328.
Smoke W1 returned 255,603,931 and each echo client verified 64 replies with
checksum 2,080. Medium used 100,000 operations per task case and 1,000
connections × 4 requests per protocol. The checksums were 5,000,050,000 for
S1/S2/L1/M1/M2, 49,998,941,184 for W1 and 8,002,000 for each echo.
Every warmup was also checked. Both presets reported `feature_unavailable`
for cross-shard L1, both T1 modes, E1, C1 and all three P1 policies.

The first exploratory 100k attempt hit the implicit 65,536-task cap, and the
preview checkout changed during compilation. Those results were discarded.
The final runs used explicit manager admission limits and stable toolchain
provenance. System swap usage was 2,581.62 MiB after smoke and after medium.

## Medium measurements

Each column below summarizes the three rounds independently. The observations
are descriptive. No comparative performance claim is based on this sample.

| Round | S1 elapsed ms | S1 peak RSS bytes | S2 elapsed ms | S2 peak RSS bytes | S2 bytes/live | S2 release to join ms |
|---|---:|---:|---:|---:|---:|---:|
| 1 | 346.880 | 16,809,984 | 543.434 | 370,802,688 | 3,708.03 | 236.145 |
| 2 | 394.306 | 24,952,832 | 545.149 | 370,769,920 | 3,707.70 | 252.525 |
| 3 | 374.854 | 23,445,504 | 536.880 | 370,737,152 | 3,707.37 | 264.061 |

Both used four workers. S2 checked the active count at the release barrier.
RSS is the whole-process wait4 high-water mark, including verification buffers.
The S1 peak does not measure concurrent residency.

| W1 workers | Median tasks/s | Median steals | Median steals/s | Efficiency |
|---:|---:|---:|---:|---:|
| 1 | 184,205 | 0 | 0 | 100.0% |
| 2 | 206,539 | 59,110 | 123,792 | 56.1% |
| 4 | 232,210 | 82,390 | 186,824 | 31.5% |

| Producers | M1 enqueues/s | M1 push P99 µs | M2 tasks/s | M2 admission P99 µs |
|---:|---:|---:|---:|---:|
| 1 | 4,208,931 | 1 | 378,361 | 33 |
| 2 | 4,222,260 | 6 | 392,445 | 46 |
| 4 | 4,405,675 | 4 | 382,260 | 157 |

M1 isolates the pre-extraction mutex lane with one consumer. M2 includes
manager admission and completion on four target workers. Rates and latency
percentiles are medians across rounds.

| Case | Operations/s | RTT P50 µs | RTT P99 µs | RTT P99.9 µs |
|---|---:|---:|---:|---:|
| L1 shared worker | 691,042 | 1 | 3 | 35 |
| L1 separate carriers | 47,803 | 10 | 177 | 1,024 |
| I1 TCP | 19,324 | 189 | 180,565.791 | 188,999.708 |
| I2 HTTP keep-alive | 12,380 | 225.125 | 290,236.500 | 299,357.875 |

Echo RTT includes client scheduling. The long tails were retained. This run
cannot attribute them to a particular scheduler or client component.

## Comparison and report checks

The [two smoke comparison commands](README.md#optional-comparisons) used Go
1.27.3 and Rust 1.96.1 with Tokio 1.54.2. Each adapter completed six ABBA
pairs against Kova for S1, S2, shared-worker L1 and I1, after one warmup per
side. The two unmatched L1 placements remained Inconclusive. These short runs
exercise the pairing protocol. They do not establish a language ranking.

The suite validator and an independent Draft 2020-12 validator accepted all
four files. Raw rounds and latency arrays were left in the local temporary
directory `/tmp/vt4-052-501/` and may be removed by the OS.

| File | SHA-256 |
|---|---|
| smoke.json | `7c458b8a377dd82588867570c216d2b45a7314e7ce20c2df126817afd2db296f` |
| medium.json | `e661b827b1067158b94ac95fdf4a2046283adcd8669df73dc527e92c3575475e` |
| compare-go.json | `06c538aa977ff49e358181310e21b0ef4bdb4deaed3be4f94e6ace31699a377c` |
| compare-rust.json | `0ef2bba9622316c3e613192daf2f814b5e890dab9568a6d6fb48895c2ac1fbef` |
