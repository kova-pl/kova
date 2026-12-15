# R13-Query Ablation Report (`kova query v3` — KOV-1591)

- **Generated (UTC)**: `2026-12-15T01:22:39Z`
- **Offline / Zero-LLM Guarantee**: Verified strictly offline (`HTTP_PROXY`/`HTTPS_PROXY` blocked, `llm_calls = 0`)
- **Compile-Verified Corpus**: `640` indexed stdlib doc-test examples (100% pass) + `15` external `@test` recipes (100% pass)

## 1. Ablation Matrix (A0 vs A1 vs A2)

| Arm | Description | Bilingual Intent R@2 | Intent MRR@2 | Diagnostic/Symptom R@2 | Cost Visibility (`schema_version: 2`) | Est. Exploration Rounds / Task |
|---|---|---:|---:|---:|---:|---:|
| **A0 (v2 Baseline)** | Positional symbol lookup only | 0.0% | — | 0.0% | 0.0% | 4.00 |
| **A1 (+ Bilingual & Error Retrieval)** | Offline BM25F+Dice EN/ZH intent + 226 diagnostic cards | 100.0% | 1.0000 | 100.0% | 0.0% | 1.00 |
| **A2 (Full Query v3)** | A1 + backward-compatible `cost` metadata + verified examples | 100.0% | 1.0000 | 100.0% | 100.0% | 1.00 (0 extra source-read rounds for cost) |

## 2. Suite Breakdown

- **Suite A — Bilingual EN/ZH Intent & Constraint Filters (`60` queries)**:
  - Recall@1: `100.0%` · Recall@2: `100.0%` · MRR@2: `1.0000` · Constraint violations: `0`
- **Suite B — Diagnostic Error-Code & Bilingual Symptom Retrieval (`20` queries)**:
  - Recall@1: `100.0%` · Recall@2: `100.0%` · MRR@2: `1.0000` · Actionable fix-card rate: `100.0%`
- **Suite C — Backward-Compatible `schema_version: 2` Structured Cost Metadata (`12` queries)**:
  - `schema_version: 2` compatibility: `100.0%` · Verified `cost` (`alloc`/`suspend`/`effects`/`complexity`) accuracy: `100.0%`
- **Net Agent Efficiency Gain**:
  - Exploration rounds reduced by **`75.0%`** (`4.00` -> `1.00` rounds/task)
  - Zero-source-read cost verification rate: **`100.0%`**

## 3. Offline Latency Distribution (`92` measured queries, Gate: P95 `< 30ms`)

| Metric | P50 (ms) | P95 (ms) | P99 (ms) | Gate (`< 30ms`) |
|---|---:|---:|---:|---|
| **In-Process (`--timings`)** | 9.043 | 10.684 | 22.786 | PASS |
| **Full Subprocess Wall-Clock** | 13.774 | 15.902 | 27.467 | PASS |

## 4. Reproduction Command

```bash
python3 scripts/run_r13_query_ablation.py --bin <path/to/kova> --out-md docs/reports/r13_query_ablation_report.md
```
