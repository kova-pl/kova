# R13-Query ablation (KOV-1591)

Measured 2026-12-15T03:24:01+00:00 on `macOS-27.0.1-arm64-arm-64bit-Mach-O`. The harness calls local binaries and reads local SDK files.

The paired Release binaries came from baseline `45dbf2fe1` (index `0342c1bbf8d90ef9`) and PR #391 at `5243f53cc` (index `dabe7581ce13d60b`). Both ran on the same Mac with their own SDKs. A compiler build was active during timing.

The previous 75% exploration-round gain is withdrawn. Intent retrieval reached 60/60 in both arms, and both used 2.00 measured rounds per intent in the scripted workflow. Symptom retrieval improved from 0/12 to 12/12.

## Retrieval

| Cases | Arm | R@1 | R@2 | MRR@2 | Unsupported |
|---|---|---:|---:|---:|---:|
| Bilingual intent | baseline | 60/60 | 60/60 | 1.0000 | 0 |
| Bilingual intent | candidate | 60/60 | 60/60 | 1.0000 | 0 |
| Diagnostic code or slug | baseline | — | — | — | 8 |
| Diagnostic code or slug | candidate | 8/8 | 8/8 | 1.0000 | 0 |
| Diagnostic symptom | baseline | 0/12 | 0/12 | 0.0000 | 0 |
| Diagnostic symptom | candidate | 12/12 | 12/12 | 1.0000 | 0 |

Both binaries use `--intent` and `--problem` on the same prompts. The baseline returned a usage error on 8 of 8 `--error` calls.

Candidate actionable fix cards at ranks 1–2 covered 8/8 exact prompts and 12/12 symptom prompts. Candidate constraint violations across the top two intent results numbered 0.

## Cost metadata

| Candidate consumer | Verified | Source reads | Mean rounds per case |
|---|---:|---:|---:|
| Cost hidden | 12/12 | 12 | 2.00 |
| Cost visible | 12/12 | 0 | 1.00 |

The cost comparison uses the same candidate results in both arms. One round is the query. The cost-hidden arm makes one additional source read using the returned identity. Verification checks schema 2, the exact symbol and recipe ID, and the complete cost object including effects.

## Compiler evidence

| Arm | First ranked recipe compiled | Expected recipe compiled | Checks passed | Doc fences passed | Mean intent rounds |
|---|---:|---:|---:|---:|---:|
| baseline | 60/60 | 60/60 | 60/60 | 97/97 (557 examples) | 2.00 |
| candidate | 60/60 | 60/60 | 60/60 | 97/97 (557 examples) | 2.00 |

Each intent runs one query, followed by a round for each attempted recipe export and compiler check. The harness tries up to two ranked results and stops after the first successful check. First-round compile rate uses rank 1 and includes every intent in its denominator. The doc counts come from the native doc runner on each published corpus.

## Latency

| Measurement | Samples | In-process P50 / P95 / P99 (ms) | Wall P50 / P95 / P99 (ms) |
|---|---:|---:|---:|
| baseline | 72 | 4.430 / 9.640 / 12.466 | 37.760 / 67.578 / 83.362 |
| candidate | 72 | 5.074 / 12.239 / 15.147 | 37.542 / 68.448 / 77.697 |
| candidate full | 92 | 4.981 / 10.903 / 15.147 | 36.971 / 66.299 / 77.697 |

The paired rows include queries supported by both binaries. The candidate full row includes exact diagnostics and cost lookups. The 30 ms gate applies to candidate in-process P95.

## R1 and Colab evidence

R1 review message `2e518c5c` recorded 36/36 strict CLI tests for the Release baseline and 39/39 for the original PR. R1 measured candidate P95 of 7.87 ms in-process and 52.86 ms wall clock across 92 queries during a concurrent build. [R1 review and rerun evidence](https://app.raft.build/artifacts/LVzqDYw8HFQ8BhyLW5sUSo)

The ticket reports five Colab failures. The available evidence contains the aggregate count. Individual test names, diagnostics, and a same-Colab baseline remain unverified. The paired macOS run above used both binaries on the same host. [PR #391](https://github.com/kova-pl/kova/pull/391)

## Fix validation for R2

- `6945bdfd6` adds the `gcd_i64` round-trip check for schema 2, schema 3 and agent output. The 41-test CLI run against the original PR binary reproduced the missing cost in that one test. The other 40 passed. A native Kova check of the repaired decoder using the generated cost record passed.
- `92a7a0168` passed the CMake `std-query-index` build with 97 of 97 fences. After substituting `Vec.missing_query_example()` and refreshing the fingerprints, the same target failed with `E0201` and produced zero index artifacts in a fresh build directory.
- `d4a5033de` passed the paired rerun above. The cost scorer rejected twelve wrong symbols and twelve wrong effects independently. Missing doc evidence and an unavailable recipe also failed their checks.
- `python3 scripts/check_decpp_budget.py` passed with zero violations.

The local Release Stage-1 rebuild reached the 300-second limit. The Debug seed build exited 241 while compiling the Stage-1 object. The full CLI run against the rebuilt candidate remains pending in the host verification environment.

## Reproduce

```sh
python3 -B scripts/run_r13_query_ablation.py \
  --baseline-bin "$baseline/build/kova" --baseline-root "$baseline" \
  --bin "$candidate/build/kova" --root "$candidate" \
  --out-json /tmp/r13-query.json --out-md /tmp/r13-query.md
```

The JSON records each query rank, the observed and expected cost objects, and the recipe export and compiler exit codes. The native runner counted 557 example functions in 97 checked fences per SDK. Each arm compiled all 15 distinct recipes through its intent results.
