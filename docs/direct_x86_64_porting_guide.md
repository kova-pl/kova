# `direct_x86_64` Porting Guide (Linux ELF64 & Windows PE/COFF)

> When linking the C wrapper, use the symbol prefix exported by the runtime archive. Pre-rename archives export `keel_rt_*` for the `kova_rt_*` calls below.

This guide covers completing the single-pass CBPIR v1 -> x86_64 body lowering on native **Linux x86_64** (`x86_64-unknown-linux-gnu`) and **Windows x86_64** (`x86_64-pc-windows-msvc`) hosts, building on the shared `direct_common` layer and the pre-built `direct_x86_64` system/platform layer.

## 1. Architecture Overview (No Heavy Cross-ISA MIR)

Direct backends stay single-pass (`CBPIR v1 -> target machine code -> object bytes`) with zero intermediate cross-ISA MIR overhead:

- **`compiler/direct_common/`** (target-independent thin shared layer):
  - `direct_types.kova`: `DirectArch`, `DirectOs`, `DirectAbi`, `DirectTarget`, `DirectMode`, `DirectError`, `DirectLowerOptions`, alignment/string helpers.
  - `direct_obj.kova`: `ObjUnit`, `ObjSection`, `ObjSymKind`, `ObjSymDef`, `ObjRelocKind`, `ObjRelocEntry`, `ObjUnwindInfo`, `ObjUnwindOp`, symbol/cstring/vtable accumulation.
  - `direct_cbpir.kova`: zero-copy `CbpirCursor`, ABI-parameterized `type_layout_for_abi` / `struct_field_for_abi`, CGU shard filtering + stackless coroutine companion expansion (`direct_expand_coro_shard`), and `>64B` Kova aggregate parity predicates (`direct_is_large_kova_agg`, `direct_fn_uses_large_agg_abi`).
- **`compiler/direct_backend.kova`**: unified router (`direct_resolve_target`, `direct_supported_target`, `direct_resolve_mode`, `direct_emit_cgu_bytes`) dispatching `Aarch64 -> direct_aarch64` and `X86_64 -> direct_x86_64`.
- **`compiler/direct_x86_64/`** (system/platform layer ready; body lowering to implement):
  - **Done**: `x64_isa.kova` (full x86_64 encoder + SSE2 + i128 + atomics + RIP-relative + `__chkstk`), `x64_abi.kova` (dual SysV/Win64 classifier, call plan, prologue/epilogue + `ObjUnwindInfo`), `x64_obj.kova` (ELF64 `.o` & PE/COFF `.obj` with `.pdata`/`.xdata` & `__imp_*`), `x64_lower.kova` (entry stub + smoke object emitter).
  - **To implement on target hosts**:
    1. `x64_regalloc.kova` — single-pass register-first allocator & frame slot manager (mirroring `direct_aarch64/arm64_regalloc.kova`).
    2. `x64_lower_ops.kova` — ALU, casts, `i128`/`u128`, SSE2 fp, text/slice/dyn, and dual-ABI call lowering (mirroring `direct_aarch64/arm64_lower_ops.kova`).
    3. `x64_lower_body.kova` — structured blocks, places, control flow, raw-SSA PHI edge copies, atomics, coroutines (mirroring `direct_aarch64/arm64_lower_body.kova`).
    4. Wire `direct_x86_64_lower_raw` in `x64_lower.kova` to lower pods, vtables, and C `main` entry wrapper (replacing the fallback stub).

## 2. Exact Dual-ABI Contracts (`x64_abi.kova`)

| Aspect | Linux System V AMD64 (`DirectAbi.SysVAmd64`) | Windows x64 MSVC (`DirectAbi.Win64`) |
| --- | --- | --- |
| Integer arg regs | `RDI, RSI, RDX, RCX, R8, R9` (6, independent bank) | `RCX, RDX, R8, R9` (4, shared positional slots 0..3) |
| Float arg regs | `XMM0..XMM7` (8, independent bank) | `XMM0..XMM3` (4, shared positional slots 0..3) |
| Return regs | `RAX:RDX`, `XMM0:XMM1` (eightbyte split <=16B) | `RAX` (int/1,2,4,8B agg) or `XMM0` (f32/f64) |
| `sret` hidden ptr | `RDI` (consumes GPR 0); callee MUST also return ptr in `RAX` | `RCX` (consumes slot 0, shifting p0 to `RDX`/`XMM1`); callee MUST also return ptr in `RAX` |
| Aggregates <=16B | Eightbyte classification (unaligned packed -> `MEMORY`); atomic reg allocation (never split reg+stack) | Strictly `1/2/4/8B` in single GPR; ALL others (3,5,6,7,12,16B) via hidden caller-copy pointer (`IndirectPtr`) or `RCX` `sret` |
| Aggregates >16B | Param `MemoryByVal` on stack (8/16B aligned); Return `Sret` (`RDI`) | Param `IndirectPtr` (caller copies to 16B-aligned temp); Return `Sret` (`RCX`) |
| **`>64B` Kova parity** | Non-extern Kova fns (`direct_fn_uses_large_agg_abi`) pass `>64B` aggregates as readonly `IndirectPtr` and return via `Sret` | Same (`IndirectPtr` + `Sret`) |
| `i128` / `u128` | 2-GPR pair (`{Int, Int}`), `RAX:RDX` return; 16B stack aligned if <2 GPRs left | `IndirectPtr` param, `RCX` `sret` return (verify against LLVM 23 `x86_64-pc-windows-msvc` lowering for runtime helpers `__divti3`/`__udivti3`) |
| Shadow / home space | `0` bytes | Mandatory `32` bytes at `[RSP + 0..31]` before every `call` |
| Stack alignment | `RSP % 16 == 0` immediately before `call` (`RSP % 16 == 8` at callee entry) | Same (`RSP % 16 == 0` before `call`) |
| Callee-saved GPRs | `RBX, RBP, R12..R15` (`0xF028`) | `RBX, RBP, RSI, RDI, R12..R15` (`0xF0E8`) |
| Callee-saved XMMs | None (`0x0000`) | `XMM6..XMM15` (`0xFFC0`) — saved with `movaps` in prologue & recorded via `UNWIND_OP_SAVE_XMM128` |
| Stack probe | None | Required when `body_alloc_bytes >= 4096`: `mov eax, N; call __chkstk; sub rsp, rax` |

## 3. Cross-Backend Parity Rules with `compiler/backend/llvm/bridge/pir_lower.cpp`

1. **`>64B` Kova aggregate ABI (`large_abi_candidates_`)**:
   - Always use `direct_fn_uses_large_agg_abi(cur, fd)` and `direct_is_large_kova_agg(cur, tid, abi)` from `direct_common.direct_cbpir`.
   - Do **not** gate eligibility on `CBPIR_FN_MAY_SUSPEND`: `pir_coro_split` clears it on defined pods while leaving it set on imported decls.
2. **VTable & Receiver-Unboxing Thunks**:
   - Mirror `arm64_lower.kova:emit_vtable_global` and `emit_vtable_thunk`.
   - Emit `CBPIR_GLOBAL_VTABLE` as 8B-aligned pointer tables in `.data` via `ObjUnit.define_ptr_table` (`Abs64` -> `R_X86_64_64` on ELF64, `IMAGE_REL_AMD64_ADDR64` on PE/COFF).
   - Mark library-partition vtables weak (`unit.mark_weak`) when `cur.entry_fn_id == CBPIR_NONE`.
3. **Win64 SEH `.pdata`/`.xdata` Unwind**:
   - Always emit function prologues/epilogues through `x64_emit_prologue` / `x64_emit_epilogue` and call `unit.add_unwind_info(x64_finalize_unwind(plan, func_end), plan.unwind_ops)`.
   - `x64_obj.kova:CoffX64Emitter` automatically builds 4-byte-aligned `.xdata` `UNWIND_INFO` entries and `.pdata` `RUNTIME_FUNCTION` relocations (`IMAGE_REL_AMD64_ADDR32NB`).
   - Do **not** emit `sub rsp` or `push` outside `x64_emit_prologue` without keeping `RBP` as the frame anchor (`UWOP_SET_FPREG`, `FrameOffset = 0`).
4. **Win64 DLL Imports & CRT Entry**:
   - For DLL-imported runtime symbols, intern via `unit.intern_dll_import(name)` (`__imp_<name>`) and call via `code.call_rip_indirect_sym(sym_id)` (`call qword ptr [rip + __imp_foo]`).
   - Note that `x64_regalloc.kova` should keep scratch/temporary pools strictly inside caller-saved registers:
     - SysV scratch pool: `RAX, R10, R11` (+ `RCX, RDX, RSI, RDI, R8, R9` after param capture); XMM pool `XMM0..XMM15`.
     - Win64 scratch pool: `RAX, R10, R11` (+ `RCX, RDX, R8, R9` after param capture; **never** clobber `RSI`/`RDI` without saving in `requested_gpr_mask`!); XMM pool `XMM0..XMM5` (or save `XMM6..XMM15` via `requested_xmm_mask`).

## 4. Implementation Sequence on Linux & Windows Hosts

1. **Milestone X1 (`x64_regalloc.kova` + scalar/control-flow MVP)**:
   - Port `arm64_regalloc.kova` (`Operand` enum, 1-slot store->load cache, spill/reload around calls) using `[RBP - off]` frame slots.
   - Implement `x64_lower_body.kova` + `x64_lower_ops.kova` for scalars, branches, loops, local calls, and C `main` wrapper (`kova_rt_set_args`, `kova_rt_domain_boot`, entry call, `kova_rt_domain_shutdown`).
   - Keep unsupported opcodes returning `DirectError.Fallback(...)` so `--backend=direct` stays 100% green at every step.
2. **Milestone X2 (Aggregates, `String`/slices, `Option`/`Result`/`enum`, vtables & coroutines)**:
   - Use `x64_assign_call_plan` for incoming param capture and outgoing call staging (remembering Win64 32B shadow space and `RSP % 16 == 0`).
   - Implement `i128`/`u128` using `x64_isa.kova` (`add/adc/sub/sbb/mul/imul/shld/shrd`) + `__divti3`/`__udivti3`/`__modti3`/`__umodti3` runtime calls.
   - Implement atomics via `lock_cmpxchg`, `lock_xadd`, `xchg_mem`, `mfence`, `pause`.
3. **Milestone X3 (Full Coverage & Differential Parity)**:
   - Reach 100% direct coverage on `examples/web_sqlite_service` (`--backend=direct-strict`) and differential parity on `tests/direct_i128_test.kova` on both Linux x86_64 and Windows x86_64.

## 5. Verification Commands

```bash
# 1. Stage-1 import/layering audit (must be 0 cycles)
python3 scripts/audit_stage1_boundaries.py

# 2. System-layer unit + binary determinism test (runs on macOS, Linux, Windows)
KOVA_X64_DUMP_DIR=/tmp/x64_smoke build/kova run tests/direct_x64_sys_test.kova
llvm-objdump -d -r /tmp/x64_smoke/smoke_linux.o
llvm-readobj --file-headers --sections --symbols --relocations /tmp/x64_smoke/smoke_linux.o
llvm-objdump -d -r /tmp/x64_smoke/smoke_win64.obj
llvm-readobj --file-headers --sections --symbols --relocations --unwind /tmp/x64_smoke/smoke_win64.obj

# 3. Graceful fallback verification (before X1 lands) / strict direct verification (after X1-X3)
KOVA_DIRECT_TRACE=1 build/kova build --backend=direct --target=x86_64-unknown-linux-gnu --emit-obj tests/direct_i128_test.kova -o /tmp/test_x64.o

# 4. Native host E2E gates (once body lowering lands on Linux/Windows x86_64)
build/kova run --backend=direct-strict tests/direct_i128_test.kova
build/kova build --backend=direct-strict examples/web_sqlite_service -o /tmp/web_sqlite
python3 examples/web_sqlite_service/verify_e2e.py /tmp/web_sqlite
```
