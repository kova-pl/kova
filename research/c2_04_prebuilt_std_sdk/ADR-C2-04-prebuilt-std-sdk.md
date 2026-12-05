# ADR-C2-04: Precompiled Frozen `std.kbm3` `mmap` Image & Prelinked SDK (`KOV-736`)

- **Status**: Adopted (`confirm-20261205-r1`, `n=30` paired events)
- **Issue**: `KOV-736` (`P-KOV-69`)
- **Production Header**: `include/keel/compile_v2/prebuilt_std_sdk.hpp`

## 1. Bottleneck Eliminated

Scanning `jihuayu/keel/std/**` (`84` `.keel` source files, `415` exported symbols) and compiling 40 standard-library objects on cold project builds previously dominated C1 microservice startup time (`~752 ms`).

## 2. Confirm Results (`84` Real `std/**/*.keel` Files, `45,392 B` Frozen `std.kbm3`)

| Workload | Candidate | vs `A` `wall_ms` (`95% CI`) | Peak RSS vs `A` | `os_write_bytes` vs `A` |
| :--- | :--- | ---: | ---: | ---: |
| `C2-04-c1-microservice-cold-build` | `B_unpacked_bmeta_and_static_archive` | `-94.33%` (`[-94.38%, -94.26%]`) | `-39.29%` | `-83.67%` |
| `C2-04-c1-microservice-cold-build` | **`C_frozen_std_kbm3_mmap_and_prelinked_sdk`** | **`-94.32%`** (`[-94.37%, -94.23%]`, **`17.6x`**) | **`-57.14%`** | **`-81.43%`** |
| `C2-04-c1-microservice-std-check` | **`C_frozen_std_kbm3_mmap_and_prelinked_sdk`** | **`-62.97%`** (`[-63.91%, -62.32%]`) | **`-75.00%`** | **`-100.00%`** (`0 B`) |
