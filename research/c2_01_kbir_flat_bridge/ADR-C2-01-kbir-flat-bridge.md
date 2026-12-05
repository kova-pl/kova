# ADR-C2-01: 8B-Aligned Binary Flat `KBIR` & Zero-Copy Sema Snapshot Bridge (`KOV-733`)

- **Status**: Adopted for Stage-1 → Backend / LSP Bridge (`confirm-20261205-r1`, `n=30` paired events)
- **Issue**: `KOV-733` (`P-KOV-69`)
- **Production Header**: `include/keel/compile_v2/kbir_flat_bridge.hpp`

## 1. Bottleneck Eliminated

`stage1/keelc_s1.keel` and `stage1/sema_json.keel` previously serialized every module into multi-megabyte ASCII `KIR 2` (`2.3 MiB` for `bootstrap/stage1_seed.kir`) and `.sema.json` strings via `71,526` piecewise string allocations, forcing C++ `KirDeserializer` and `JsonReader` to re-lex and re-parse them.

## 2. Confirm Results on Real `bootstrap/stage1_seed.kir` (`111` Structs, `2,261` Functions)

| Workload | Candidate | vs `A` `wall_ms` (`95% CI`) | Peak RSS vs `A` | Payload Bytes vs `A` |
| :--- | :--- | ---: | ---: | ---: |
| `C2-01-stage1-seed-full-bridge` | `B_buffered_ascii_kir2_stream` | `-71.35%` (`[-71.68%, -70.82%]`) | `-35.71%` | `-2.11%` |
| `C2-01-stage1-seed-full-bridge` | **`C_kbir_flat_soa_zerocopy`** | **`-81.21%`** (`[-81.66%, -81.01%]`, **`5.32x`**) | **`-67.86%`** | **`-64.11%`** (`2.52 MB → 0.90 MB`) |
| `C2-01-lsp-sema-snapshot-read` | **`C_kbir_flat_soa_zerocopy`** | **`-98.72%`** (`[-98.74%, -98.69%]`, **`78.1x`**) | **`-78.57%`** | **`-64.11%`** |
