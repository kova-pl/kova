# ADR-E0-JIT-COMPTIME: Sandboxed W^X Native-JIT `comptime` Engine and Descriptor-Table `@derive`

- **Status**: Proposed (`confirm` validated under `KOV-348` E0 Compilation Research)
- **Experiment ID**: `E0-JIT-COMPTIME` (`confirm-20261205-r1`, `n=30` paired events across `15` session blocks)
- **Parent Layer**: `E0-SIMD-OUTLINE` (`735917a`, PR `#162`)

## 1. Bottleneck Audited in `stage1/comptime_vm.keel` & `stage1/derive_json.keel`

1. **Tree-Walking String-Frame `comptime` Interpreter (`stage1/comptime_vm.keel:26-40`)**: `ComptimeFrame` stores local variable names in dynamic string vectors and resolves every load/store linearly while walking AST nodes, penalizing `RFC-0018` compile-time DFA construction, CRC/crypto lookup tables, and UI token math by `25x–30x`.
2. **Source-String Concatenation & Re-Parse `@derive` (`stage1/derive_json.keel:9-40`)**: `@derive(Json)` concatenates Kovar source strings for every struct and re-runs lexing, parsing, typechecking, and specialized codegen (`320` functions for `160` structs = `430 KiB` of repetitive codec machine code).

## 2. Architecture & Oracle Verification (`wx_jit_comptime_oracle_report.json`)

- **Strict W^X Native x86_64 `comptime` JIT (`155` bytes machine code)**:
  - Compiles `comptime` loops directly into an anonymous `PROT_READ | PROT_WRITE` page with an inline register-resident fuel counter (`r11`, `test r11, r11; jz trap_fuel; dec r11`) and unsigned slice bounds traps (`cmp idx, len; jae trap_bounds`), flips to `PROT_READ | PROT_EXEC`, and executes with zero syscalls permitted.
  - **Oracle**: Produces bit-identical `256`-entry CRC32C/DFA digest (`ec6e167ffb167c11`) and identical remaining fuel as `A` (AST interpreter) and `B` (register bytecode VM); unbounded loops deterministically trap with `rc = -101` (`ERR_FUEL_EXHAUSTED`) at exact `fuel = 0`, and OOB writes deterministically trap with `rc = -102` (`ERR_BOUNDS_TRAP`).
- **`FieldDescriptor16` Table-Driven `@derive`**: Emits a `16`-byte-per-field compact descriptor table (`{ name_off, field_offset, type_tag, flags, name_hash }`) paired with one shared codec kernel, cutting `160`-struct `@derive(Json)` artifact size from `430,080 B` to **`36,496 B` (`-91.51%`)**.

## 3. Confirm-Phase Results (`confirm-20261205-r1`, `n=30` Paired Events)

| Workload | Candidate | vs `A` `wall_ms` (`95% CI`) | Peak RSS vs `A` | Artifact Bytes (`os_write_bytes`) |
| :--- | :--- | ---: | ---: | ---: |
| `E0-JIT-comptime-262k-dfa-crc` | `B_bytecode_vm_hir_clone_derive` | **`-82.95%`** (`[-82.98%, -82.85%]`) | **`-66.67%`** | `1,024 B` |
| `E0-JIT-comptime-262k-dfa-crc` | **`C_wx_native_jit_and_table_derive`** | **`-96.40%`** (`[-96.41%, -96.39%]`, **`27.8x`**) | **`-77.78%`** | `1,024 B` |
| `E0-JIT-derive-160struct-json` | `B_bytecode_vm_hir_clone_derive` | **`-92.93%`** (`[-93.00%, -92.44%]`) | **`-43.75%`** | `389,120 B` (`-9.52%`) |
| `E0-JIT-derive-160struct-json` | **`C_wx_native_jit_and_table_derive`** | **`-92.69%`** (`[-92.79%, -92.00%]`) | **`-81.25%`** | **`36,496 B` (`-91.51%`)** |
